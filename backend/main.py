import asyncio
import contextlib
import json
import os
import re
import secrets
import subprocess
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import agents, auth, db, jobs, services, style
from .services import sgc_dir
from .agents import (MODEL_NAME_RE, always_rule, check_claude_md_exclusion, kill_tree, mcp_available, parse_status, parse_summary, run_turn,
                     strip_status, tool_summary, wants_fresh)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.getenv("PORT", "8787"))
MAX_ROUNDS = int(os.getenv("MAX_ROUNDS", "15"))
DEFAULT_WORKSPACE = os.getenv("DEFAULT_WORKSPACE", "")
INDEX = os.path.join(ROOT, "frontend", "index.html")
SKIP_STARTUP_CHECK = os.getenv("SKIP_STARTUP_CHECK") == "1"
AUTO_RESUME_GRACE = 60  # seconds after a usage-limit reset before auto-resuming
SCREENSHOT_TOOL = os.path.join(ROOT, "tools", "screenshot.py")
SVC_TOOL = os.path.join(ROOT, "tools", "svc.py")
ATT_MAX = 20 * 1024 * 1024
ATT_FOLDERS = ("attachments", "screenshots")  # under <workspace>/.sgc/; the only folders files are served from
# no slashes or leading dot, and only types the browser shows as images/PDF (never html/svg from our origin)
SAFE_FILE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,150}\.(png|jpg|gif|webp|pdf)\Z")
startup_warning = None


def reset_stale_runs():
    # Drivers and processes don't survive a restart, so 'running' would be a lie; Resume picks up from the db.
    db.conn.execute("UPDATE runs SET status='paused' WHERE status='running'")


async def startup_check():
    """claudeMdExcludes is undocumented; make sure a CLI update hasn't silently broken it."""
    global startup_warning
    try:
        warning, version = await check_claude_md_exclusion()
    except Exception as e:
        warning, version = f"CLAUDE.md self-check errored: {e!r}", "unknown"
    print(f"[sgc] CLAUDE.md exclusion self-check, Claude Code {version}: {'FAILED' if warning else 'ok'}", flush=True)
    if warning:
        startup_warning = f"{warning} (Claude Code {version})"
        print(f"[sgc] WARNING: {startup_warning}", flush=True)
        await broadcast(t="warning", text=startup_warning)


@asynccontextmanager
async def lifespan(app):
    reset_stale_runs()
    reschedule_auto_resumes()
    await services.restart_all()
    asyncio.create_task(keep_warm())
    if SKIP_STARTUP_CHECK:
        print("[sgc] CLAUDE.md self-check skipped (SKIP_STARTUP_CHECK=1)", flush=True)
    else:
        asyncio.create_task(startup_check())  # background: costs one short turn, mustn't block the page
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(auth.Guard)
app.include_router(auth.router)
sockets: set[WebSocket] = set()
# ponytail: in-memory per-run state; reset_stale_runs() pauses leftover 'running' runs at startup
want_loop: dict[int, bool] = {}
drivers: dict[int, asyncio.Task] = {}
procs: dict[int, set] = {}
busy_threads: set[int] = set()
auto_resumes: dict[int, asyncio.Task] = {}
speaking: dict[int, dict] = {}  # thread_id -> {role, since, tool, perm}, so a reloaded page can show who's working
perm_waits: dict[str, asyncio.Future] = {}  # permission request id -> Aditya's answer ("allow" | "always" | "deny")
# Claude Code keeps prompt cache for an hour; resuming a session after that re-writes its whole context at 2x input
# price (chessy: four cold resumes cost a third of the Executor's spend), so the Executor starts fresh instead.
WARM_SECS = 55 * 60
RETRY_WAIT = 20  # seconds before the one retry of a crashed turn; longer than Claude Code's auto-update takes
# The Planner does the same once its context is big enough for the re-write to hurt: a cold session is replaced by a
# fresh one seeded with its own handoff notes (written on its first keep-alive after a turn, while still warm) plus
# the chat since. Below PLANNER_FRESH_CTX the seed would cost about what the re-write does, so it just resumes.
PLANNER_FRESH_CTX = 40_000  # tokens
SEED_CHARS = 60_000  # ~15k tokens of recent chat in the seed; Aditya's older messages are kept on top of this
# Rollover: a warm Planner whose context passes this writes handoff notes and continues in a fresh session, rather than
# re-reading it all every call until Claude Code's generic auto-compact at 200k. 0 = off.
PLANNER_ROLLOVER_TOKENS = int(os.getenv("PLANNER_ROLLOVER_TOKENS", "120000"))
HANDOFF_PROMPT = (
    "[From sgc, not Aditya. No tools. A fresh Planner session may take over from this one (when its context is full or "
    "its cache has gone cold), starting from the notes you write now plus your last message and the chat after it, "
    "with none of your current memory. Write those handoff "
    "notes: what Aditya wants (quote his exact words where they matter), decisions made and why, what is built and "
    "verified so far, what is in progress or broken, the remaining plan in order, what you learned about the codebase "
    "that would be costly to rediscover (key files, commands, gotchas), and anything you were about to check. Be "
    "complete and specific rather than short. No STATUS line.]")
SEED_HEAD = ("[sgc: your previous session was retired (full context or cold cache), so this is a fresh one and you "
             "remember nothing of this run directly. Below is what carries over. Trust the workspace over the notes: read the files and `git log` "
             "before deciding anything that depends on the current state of the code.]")
# Keep-alive: a one-line turn reads the whole context from cache, which restarts its hour (tested: 89k read, 1k written,
# 19 out, same session; ~$0.03 on Opus vs ~$0.71 to re-write that context cold). Pings only go to a session that is
# still warm, every ~50 min, until KEEP_WARM_HOURS after the run's last message; then it's left to go cold.
KEEP_WARM_HOURS = float(os.getenv("KEEP_WARM_HOURS", "8"))
PING_AFTER, PING_BEFORE = 50 * 60, 58 * 60  # ping a session whose cache was last used in this window
PING_PROMPT = "[Keep-alive from sgc so the prompt cache stays warm. Reply with just: ok. No tools.]"
touched: dict[str, float] = {}  # session id -> when its cache was last used (turn or ping)
session_locks: dict[str, asyncio.Lock] = {}  # a ping and a real turn never append to the same session at once


async def broadcast(**event):
    for ws in list(sockets):
        try:
            await ws.send_json(event)
        except Exception:
            sockets.discard(ws)


services.notify = broadcast
svc_tokens: dict[str, int] = {}  # per-run token for tools/svc.py, handed to the Executor in its env; new each start


def run_token(run_id):
    tok = next((t for t, r in svc_tokens.items() if r == run_id), None)
    if not tok:
        tok = secrets.token_urlsafe(24)
        svc_tokens[tok] = run_id
    return tok


async def set_run(run_id, **fields):
    run = db.update_run(run_id, **fields)
    await broadcast(t="run", run=run)
    return run


async def post(run_id, thread_id, role, content, meta=None):
    if role in ("planner", "executor") and (s := parse_summary(content)):
        meta = {**(meta or {}), "summary": s}  # shown when Aditya folds the chat
    msg = db.add_message(run_id, thread_id, role, content, meta)
    await broadcast(t="msg", msg=msg)
    return msg


def sniff(head):
    """File type from its first bytes, never from the name."""
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    for magic, ext in ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"),
                       (b"GIF89a", "gif"), (b"%PDF-", "pdf")):
        if head.startswith(magic):
            return ext
    return None


def att_path(ws, folder, file):
    """Absolute path of an attachment/screenshot, or None if the name could point anywhere else."""
    if folder not in ATT_FOLDERS or not SAFE_FILE.match(file):
        return None
    base = os.path.realpath(os.path.join(ws, ".sgc", folder))
    path = os.path.realpath(os.path.join(base, file))
    return path if os.path.dirname(path) == base and os.path.isfile(path) else None


def att_meta(folder, file, name=""):
    return {"folder": folder, "file": file, "name": name or file, "kind": "pdf" if file.endswith(".pdf") else "image"}


def att_note(ws, atts, what):
    if not atts:
        return ""
    lines = [f"- {os.path.join(ws, '.sgc', a['folder'], a['file'])}" + (f" ({a['name']})" if a["name"] != a["file"] else "")
             for a in atts]
    return f"\n\n{what} (open each with the Read tool):\n" + "\n".join(lines)


def svc_note(run_id, ws):
    rows = services.listing(run_id)
    if not rows:
        return ""
    lines = [f"- {r['name']}: {r['status']}" + (f" (exit {r['exit_code']})" if r["exit_code"] is not None else "")
             + f", `{r['command']}`, log {services.log_path(ws, r['name'])}" for r in rows]
    return "\n\nServices (long-running processes; read a log with the Read tool when something fails):\n" + "\n".join(lines)


def git(cwd, *args):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return (p.stdout + p.stderr).strip(), p.returncode


async def agent_turn(run_id, thread_id, role, prompt, resume=None, fork=False, env=None, on_session=None):
    """One claude turn with live streaming to the UI."""
    run = db.get_run(run_id)

    async def on_text(text):
        steps.append(["text", text])
        await broadcast(t="live", run_id=run_id, thread_id=thread_id, role=role, text=text)

    async def on_delta(text):
        await broadcast(t="live_delta", run_id=run_id, thread_id=thread_id, role=role, text=text)

    async def on_tool(summary):
        speaking[thread_id]["tool"] = summary
        steps.append(["tool", summary])
        await broadcast(t="live_tool", run_id=run_id, thread_id=thread_id, role=role, tool=summary)

    async def on_permission(req):
        """Show the request in the live card and wait for Aditya. Stop kills the process, which cancels this."""
        perm = {"id": req.get("tool_use_id") or uuid.uuid4().hex, "tool": req.get("display_name") or req.get("tool_name"),
                "detail": req.get("description") or "", "summary": tool_summary({"name": req.get("tool_name"), "input": req.get("input")}),
                "always": bool(always_rule(req))}
        fut = perm_waits[perm["id"]] = asyncio.get_running_loop().create_future()
        speaking[thread_id]["perm"] = perm
        await broadcast(t="perm", run_id=run_id, thread_id=thread_id, perm=perm)
        try:
            return await fut
        finally:
            perm_waits.pop(perm["id"], None)
            if thread_id in speaking:
                speaking[thread_id]["perm"] = None
            await broadcast(t="perm", run_id=run_id, thread_id=thread_id, perm=None)

    def on_proc(p):
        procs.setdefault(run_id, set()).add(p)
        jobs.assign(run_id, p.pid)  # so Stop also gets whatever the agent leaves running

    steps = []  # what it said and did, in order: the Activity panel's feed, live and (in the message's meta) afterwards
    speaking[thread_id] = {"role": role, "since": time.time(), "tool": None, "perm": None, "steps": steps}
    await broadcast(t="typing", run_id=run_id, thread_id=thread_id, role=role, on=True,
                    since=speaking[thread_id]["since"])
    async def turn():
        async with session_lock(resume, fork):
            return await run_turn(role, prompt, run["workspace"], resume=resume, fork=fork, on_text=on_text, on_delta=on_delta,
                                  on_tool=on_tool, on_proc=on_proc, on_session=on_session, env=env,
                                  on_permission=on_permission if role == "executor" else None, **turn_settings(run, role))

    try:  # the model is read per turn, so a change applies from this agent's next turn (same session)
        res = await turn()
        if crashed(res) and not res.get("started", True) and not res.get("no_session"):
            await asyncio.sleep(RETRY_WAIT)  # claude itself didn't start, so nothing was done: just run it again
            res = await turn()
        if res.get("session_id"):
            touched[res["session_id"]] = time.time()
        # the closing text block is the message itself; don't store it twice
        res["steps"] = steps[:-1] if steps and steps[-1] == ["text", res["text"]] else steps
        return res
    finally:
        speaking.pop(thread_id, None)
        procs[run_id] = {p for p in procs.get(run_id, ()) if p.returncode is None}
        await broadcast(t="typing", run_id=run_id, thread_id=thread_id, role=role, on=False)


def crashed(res):
    """The turn failed for a reason other than a usage limit or a rejected model, which have their own handling."""
    return res["is_error"] and not res["limited"] and not res["model_error"]


limits = db.kv_get("limits") or {}  # {windows: {five_hour: {used: 0-1, resets_at: unix}, seven_day: ...}, at: unix}


async def record_limits(info):
    """Keep the plan's usage from a turn's rate_limit_event for the UI. Display only: nothing pauses on it."""
    windows = dict(limits.get("windows") or {})
    for name, w in (info.get("unifiedWindows") or {}).items():
        if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
            windows[name] = {"used": w["utilization"], "resets_at": w.get("resetsAt")}
    # a rejection may come without the windows; errorCode means the model isn't on the plan, not that usage ran out
    if info.get("status") == "rejected" and info.get("rateLimitType") and not info.get("errorCode"):
        windows[info["rateLimitType"]] = {"used": 1, "resets_at": info.get("resetsAt")}
    if windows:
        limits.update(windows=windows, at=time.time())
        db.kv_set("limits", limits)
        await broadcast(t="limits", limits=limits)


agents.on_limits = record_limits


def turn_settings(run, role):
    """Everything that shapes an agent's prompt prefix. Pings must send the same, or they'd miss the cache."""
    return {"model": run[f"{role}_model"], "mcp": json.loads(run["mcp_servers"] or "[]"),
            "bypass": role == "executor" and bool(run["executor_bypass"])}


def session_lock(resume, fork):
    if not resume or fork:  # a new or forked session appends to nothing shared
        return contextlib.nullcontext()
    return session_locks.setdefault(resume, asyncio.Lock())


def last_used(run, role):
    """When this agent's session last hit the cache: our own record, else (after a server restart) its last message."""
    sid = run[f"{role}_session"]
    if sid in touched:
        return touched[sid]
    t = db.one("SELECT max(created_at) AS t FROM messages WHERE run_id=? AND role=?", run["id"], role)["t"]
    return datetime.fromisoformat(t).timestamp() if t else None


def due_pings(now):
    """(run, role) pairs whose session is still warm but due a keep-alive."""
    out = []
    for run in db.all_("SELECT * FROM runs WHERE archived=0 AND auto_resume_at IS NULL "
                       "AND status IN ('discussing', 'running', 'paused')"):  # a limit pause would just fail the ping
        last = db.one("SELECT max(created_at) AS t FROM messages WHERE run_id=?", run["id"])["t"]
        if not last or now - datetime.fromisoformat(last).timestamp() > KEEP_WARM_HOURS * 3600:
            continue
        for role in ("planner", "executor"):
            t = run[f"{role}_session"] and last_used(run, role)
            if t and PING_AFTER < now - t < PING_BEFORE:
                out.append((run, role))
    return out


async def ping(run, role):
    sid = run[f"{role}_session"]
    lock = session_locks.setdefault(sid, asyncio.Lock())
    if lock.locked():  # a real turn is using it, which keeps it warm anyway
        return
    # the Planner's first ping after new chat doubles as its handoff notes, in case the session goes cold later
    newest = db.one("SELECT max(id) AS n FROM messages WHERE thread_id=?", db.main_thread(run["id"])["id"])["n"] or 0
    notes = (role == "planner" and planner_ctx(run) >= PLANNER_FRESH_CTX
             and newest > json.loads(run["planner_handoff"] or "{}").get("upto", 0))
    async with lock:
        res = await run_turn(role, HANDOFF_PROMPT if notes else PING_PROMPT, run["workspace"], resume=sid,
                             **turn_settings(run, role), on_proc=lambda p: jobs.assign(run["id"], p.pid))
    if res.get("session_id") and not res["is_error"]:  # a failed ping refreshed nothing; it's retried while still warm
        touched[res["session_id"]] = time.time()
        if notes and res["text"].strip():
            save_handoff(run, res["text"], newest)
    u = res.get("usage") or {}
    print(f"[sgc] keep-alive run {run['id']} {role}: {u.get('ctx', 0) // 1000}k context, "
          f"{'error: ' + res['text'][:120] if res['is_error'] else 'ok'}", flush=True)


async def keep_warm():
    if KEEP_WARM_HOURS <= 0:
        return
    while True:
        await asyncio.sleep(120)
        try:
            for run, role in due_pings(time.time()):
                await ping(run, role)
        except Exception:
            traceback.print_exc()


def pending_for_planner(run_id, thread_id):
    """Main-thread messages the planner hasn't seen yet: everything to it since its last reply."""
    last = db.one("SELECT * FROM messages WHERE thread_id=? AND role='planner' ORDER BY id DESC LIMIT 1", thread_id)
    # "seen" = the newest input that reply was given; anything posted while it was being written is still pending
    seen = last["meta"].get("seen", last["id"]) if last else 0
    msgs = db.all_("SELECT * FROM messages WHERE thread_id=? AND id>? ORDER BY id", thread_id, seen)
    return [m for m in msgs if m["role"] in ("aditya", "executor") or m["meta"].get("to_planner")]


PLANNING_NOTE = ("[Planning phase: Aditya hasn't pressed Start building. Only discuss and refine the plan with him. "
                 "Don't write instructions for the Executor yet; you'll be asked for the first one when he presses Start.]"
                 "\n\n")


def planner_prompt(msgs, ws):
    parts = []
    for m in msgs:
        atts = m["meta"].get("attachments")
        if m["role"] == "executor":
            parts.append(f"Executor report (round {m['meta'].get('round')}):\n{m['content']}\n\n"
                         f"git diff --stat HEAD~1:\n{m['meta'].get('diffstat') or '(no changes)'}"
                         + att_note(ws, atts, "New screenshots from this round") + svc_note(m["run_id"], ws))
        elif m["role"] == "aditya":
            parts.append(f"Aditya: {m['content']}" + att_note(ws, atts, "Aditya attached"))
        elif m["meta"].get("to_planner"):
            parts.append(f"[System] {m['content']}")
    return "\n\n---\n\n".join(parts)


async def post_model_error(run_id, thread_id, who, res):
    chosen = db.get_run(run_id)[f"{who.lower()}_model"] or "the default model"
    await post(run_id, thread_id, "system",
               f"Claude Code rejected the {who} model ({chosen}). Nothing was retried, and a running loop is paused. "
               f"Pick another {who} model from the model menu in the header, then Resume or send your message "
               f"again.\n\n{res['text']}", {"model_error": True})


async def post_limit(run_id, thread_id, who, res, loop=False):
    """Report a usage limit; if the loop was running and the reset time is known, schedule an auto-resume."""
    ts = res["limited"].get("resets_at")
    if ts and loop:
        at = ts + AUTO_RESUME_GRACE
        await set_run(run_id, auto_resume_at=at)
        schedule_auto_resume(run_id, at)
        tail = f" Auto-resuming at {datetime.fromtimestamp(at):%H:%M on %b %d}."
    elif ts:
        tail = f" It resets around {datetime.fromtimestamp(ts):%H:%M on %b %d}. Resume after the reset."
    else:
        tail = " Resume after the reset."
    await post(run_id, thread_id, "system",
               f"{who} hit the Claude usage limit, so the run is paused.{tail}\n\n{res['text']}",
               {"limit": True, "who": who.lower(), "usage": res.get("usage")})  # its tokens still count


def schedule_auto_resume(run_id, at):
    if old := auto_resumes.pop(run_id, None):
        old.cancel()
    auto_resumes[run_id] = asyncio.create_task(auto_resume(run_id, at))


async def auto_resume(run_id, at):
    await asyncio.sleep(max(0, at - time.time()))
    while run_id in drivers:  # the driver that hit the limit may still be winding down
        await asyncio.sleep(0.1)
    auto_resumes.pop(run_id, None)
    run = await set_run(run_id, auto_resume_at=None)
    if run["status"] == "paused":
        await post(run_id, db.main_thread(run_id)["id"], "system", "Usage limit should have reset; auto-resuming.")
        await resume_loop(run_id)


async def cancel_auto_resume(run_id):
    if task := auto_resumes.pop(run_id, None):
        task.cancel()
    if db.get_run(run_id)["auto_resume_at"] is not None:
        await set_run(run_id, auto_resume_at=None)


def reschedule_auto_resumes():
    # scheduled tasks die with the server; the time is on the run, so put them back (overdue ones fire at once)
    for run in db.all_("SELECT id, auto_resume_at FROM runs WHERE auto_resume_at IS NOT NULL"):
        schedule_auto_resume(run["id"], run["auto_resume_at"])


async def resume_loop(run_id):
    want_loop[run_id] = True
    await set_run(run_id, status="running")
    kick(run_id)


def planner_ctx(run):
    """Context size (tokens) of the main Planner's last turn; 0 if unknown."""
    m = db.one("SELECT * FROM messages WHERE thread_id=? AND role='planner' ORDER BY id DESC LIMIT 1",
               db.main_thread(run["id"])["id"])
    return ((m or {"meta": {}})["meta"].get("usage") or {}).get("ctx") or 0


def planner_cold(run):
    """True when resuming the Planner's session would re-write a big context: start fresh from planner_seed() instead."""
    t = run["planner_session"] and last_used(run, "planner")
    return bool(t) and time.time() - t >= WARM_SECS and planner_ctx(run) >= PLANNER_FRESH_CTX


def save_handoff(run, text, upto):
    """Keep the Planner's notes, written knowing the main thread up to message id `upto`. The seed repeats the chat
    from the Planner's last message on, so the instruction in flight reaches the fresh session word for word."""
    last = db.one("SELECT max(id) AS n FROM messages WHERE thread_id=? AND role='planner' AND id<=?",
                  db.main_thread(run["id"])["id"], upto)["n"]
    db.update_run(run["id"], planner_handoff=json.dumps({"seen": last - 1 if last else upto, "upto": upto, "text": text}))


async def planner_rollover(run, thread, upto):
    """The (warm) Planner writes handoff notes so this turn can start a fresh session from them. False if the notes
    didn't come: then it carries on in the old session."""
    if json.loads(run["planner_handoff"] or "{}").get("upto") == upto:  # a retry: the notes are already current
        return True
    await post(run["id"], thread["id"], "system", f"Planner context is at {planner_ctx(run) // 1000}k tokens: it is "
               "writing handoff notes, then continues in a fresh session.")
    res = await agent_turn(run["id"], thread["id"], "planner", HANDOFF_PROMPT, resume=run["planner_session"])
    if res["is_error"] or res["limited"] or res["model_error"] or not res["text"].strip():
        return False
    save_handoff(run, res["text"], upto)
    return True


def planner_seed(run, before=None):
    """What a fresh Planner session starts from: its handoff notes, then the main-thread chat since them (up to message
    id `before`). Without notes (asleep or limit-paused before the first keep-alive) it's the chat alone."""
    note = json.loads(run["planner_handoff"] or "null") or {"seen": 0, "text": ""}
    msgs = db.all_("SELECT * FROM messages WHERE thread_id=? AND id>? AND id<? AND role IN ('aditya','planner','executor') "
                   "ORDER BY id", db.main_thread(run["id"])["id"], note["seen"], before or 1 << 62)
    n, size = 0, 0
    for m in reversed(msgs):  # as many of the newest messages as fit, always at least one
        size += len(m["content"])
        if n and size > SEED_CHARS:
            break
        n += 1
    recent = msgs[len(msgs) - n:]
    older = [m for m in msgs[:len(msgs) - n] if m["role"] == "aditya"]  # his words are the requirements: never dropped

    def fmt(m, cap=None):
        who = {"aditya": "Aditya", "planner": "Planner (you)",
               "executor": f"Executor report (round {m['meta'].get('round')})"}[m["role"]]
        return f"{who}: {m['content'][:cap]}" + att_note(run["workspace"], m["meta"].get("attachments"), "Attached")

    parts = [SEED_HEAD]
    if note["text"]:
        parts.append("Your handoff notes, written before the session went cold:\n\n" + note["text"])
    if older:
        parts.append("Earlier messages from Aditya (the replies in between are left out):\n\n"
                     + "\n\n".join(fmt(m, 4000) for m in older))
    if recent:
        parts.append(("Your last message before those notes, and the chat since" if note["text"] else "The most recent chat")
                     + ":\n\n"
                     + "\n\n".join(map(fmt, recent)))
    return "\n\n---\n\n".join(parts) + "\n\n---\n\nNew for you now:\n\n"


def model_slug(run, role):
    """Which model an agent runs on, as a prompting-notes slug. The setting can be an alias ("opus") or empty (the CLI
    default), so go by what that setting last resolved to. None if it can't be told yet."""
    setting = run[f"{role}_model"] or ""
    if s := style.slug(setting):
        return s
    last = db.one("SELECT json_extract(meta_json, '$.model') AS m FROM messages WHERE m IS NOT NULL "
                  "AND json_extract(meta_json, '$.asked')=? ORDER BY id DESC LIMIT 1", setting)
    if not last and not setting:  # messages from before `asked` was stored: this run's last model is the best guess
        last = db.one("SELECT json_extract(meta_json, '$.model') AS m FROM messages WHERE m IS NOT NULL "
                      "AND run_id=? ORDER BY id DESC LIMIT 1", run["id"])
    return style.slug(last["m"]) if last else style.newest(setting.split("[")[0].lower()) if setting else None


async def style_note(run, fresh):
    """(slug, text): Anthropic's prompting notes for the Executor's model. Text only when the Planner's session doesn't
    have them yet: a new session, or the Executor's model changed. Sent as a message because the system prompt is
    fixed per session (changing it would also miss the cache)."""
    s = model_slug(run, "executor")
    notes = s and await style.ensure(s)
    if not notes:
        return None, ""
    if not fresh and json.loads(run["planner_notes"] or "null") == [run["planner_session"], s]:
        return s, ""
    return s, (f"[From sgc, not Aditya: the Executor now runs on {style.title(s)}. Write its instructions in the way "
               f"that model works best with, using these notes from Anthropic's prompting guide. They replace notes for "
               f"any earlier model. They are about wording and scope only: what to build is still up to Aditya, and "
               f"your own rules still hold. Don't quote or mention them.\n\n{notes}]\n\n")


async def planner_step(run_id, thread, pending):
    run = db.get_run(run_id)
    prompt = planner_prompt(pending, run["workspace"])
    cold = planner_cold(run)
    if (not cold and run["planner_session"] and 0 < PLANNER_ROLLOVER_TOKENS <= planner_ctx(run)
            and await planner_rollover(run, thread, pending[0]["id"] - 1)):
        cold, run = True, db.get_run(run_id)
    if cold:
        prompt = planner_seed(run, pending[0]["id"]) + prompt
    slug = None
    if run["status"] == "discussing":  # the system prompt alone didn't stop early instructions
        prompt = PLANNING_NOTE + prompt
    else:
        slug, note = await style_note(run, cold or not run["planner_session"])
        prompt = note + prompt
    res = await agent_turn(run_id, thread["id"], "planner", prompt, resume=None if cold else run["planner_session"])
    # a fresh session whose first turn failed may hold nothing: keep the old id so the retry is seeded again
    if res["session_id"] and not (cold and (res["is_error"] or res["limited"] or res["model_error"])):
        await set_run(run_id, planner_session=res["session_id"])
    if res["model_error"]:  # inputs stay pending, so Resume with another model retries them
        await post_model_error(run_id, thread["id"], "Planner", res)
        return "ERROR"
    if res["limited"]:  # same as an error: inputs stay pending for the retry
        await post_limit(run_id, thread["id"], "Planner", res, loop=want_loop.get(run_id))
        return "ERROR"
    if res["is_error"]:
        # Not a planner message: pending_for_planner() counts from the last planner message,
        # so the executor report / Aditya's message stay pending and are re-sent on retry.
        await post(run_id, thread["id"], "system", f"Planner turn failed. Resume or send a message to retry.\n\n{res['text']}")
        return "ERROR"
    if slug:
        await set_run(run_id, planner_notes=json.dumps([res["session_id"], slug]))
    status = parse_status(res["text"])
    await post(run_id, thread["id"], "planner", res["text"],
               {"status": status, "tools": res["tools"], "steps": res["steps"], "model": res["model"], "usage": res.get("usage"),
                "asked": run["planner_model"] or "", "style": slug,
                "seen": pending[-1]["id"], "new_session": cold})
    return status


def executor_resume(run):
    """The Executor's session while its prompt cache is still warm (keep-alives count), else None (fresh session)."""
    t = run["executor_session"] and last_used(run, "executor")
    return run["executor_session"] if t and time.time() - t < WARM_SECS else None


# An Executor turn that was cut off (usage limit, Stop, server restart) continues in its own session, even a cold one:
# re-writing the cache once costs far less than redoing the work.
CUT_SAME = ("[From sgc: your last turn was cut off before you finished (usage limit, Stop or a restart). Carry on from "
            "where you left off and don't redo finished work: it is in this conversation and your edits are on disk. "
            "First check whatever was in progress, since a command may have been killed midway and services or "
            "background processes may be gone. Your report should cover the whole instruction, repeated here:]\n\n")
CUT_NEW = ("[From sgc: your last turn was cut off before you finished (usage limit, Stop or a restart). Your edits are "
           "still on disk, but a command may have been killed midway and services or background processes may be gone. "
           "The Planner has since written this new instruction; where it differs from the old one, follow it:]\n\n")
CUT_LOST = ("[From sgc: an earlier Executor session was cut off partway through this work and can't be reopened, so you "
            "don't remember it. Its edits are still on disk, uncommitted: read `git status` and `git diff` first and "
            "continue from there instead of starting over.]\n\n")


async def executor_step(run_id, thread, task, msg_id, fresh=False, retry=True):
    """msg_id: the Planner message holding the instruction (task). Returns False if a usage limit or a crash cut it off:
    the round isn't counted or committed, and Resume continues it."""
    run = db.get_run(run_id)
    n, ws = run["round"] + 1, run["workspace"]
    cut = json.loads(run["executor_cut"] or "null")
    same = bool(cut) and cut["msg"] == msg_id
    shots, started = sgc_dir(ws, "screenshots"), cut["started"] if cut else time.time()
    sgc_dir(ws, "logs")
    instruction = (f"{task}\n\n[Round {n}. Screenshot helper: python \"{SCREENSHOT_TOOL}\" <url-or-html-file> <name> "
                    f"saves .sgc/screenshots/round-{n}-<name>-1440.png and -390.png. Services helper: python "
                    f"\"{SVC_TOOL}\" start <name> -- <command> | stop <name> | restart <name> | status | logs <name> "
                    f"[--tail N]; logs are in .sgc/logs/<name>.log. Run each helper exactly in that form as its own "
                    f"command from the workspace (round and token are already set): an env-var prefix, cd, && or ; "
                    f"gets it blocked]")

    async def on_session(sid):  # saved up front: Stop or a crash never gets as far as the turn's result
        await set_run(run_id, executor_session=sid, executor_cut=json.dumps({"msg": msg_id, "started": started}))

    if cut and (same or not fresh):
        resume, note = run["executor_session"], CUT_SAME if same else CUT_NEW
    else:  # fresh: the Planner moved to an unrelated task
        resume, note = None if fresh else executor_resume(run), ""
    env = {"SGC_ROUND": str(n), "SGC_RUN_TOKEN": run_token(run_id), "SGC_SVC_URL": f"http://127.0.0.1:{PORT}/svc"}
    res = await agent_turn(run_id, thread["id"], "executor", note + instruction, resume=resume, env=env,
                           on_session=on_session)
    if resume and res.get("no_session"):  # cut off before Claude Code saved it, or its history was cleaned up
        resume = None
        res = await agent_turn(run_id, thread["id"], "executor", (CUT_LOST if cut else "") + instruction, env=env,
                               on_session=on_session)
    if res["session_id"]:
        await set_run(run_id, executor_session=res["session_id"])
    if res["model_error"]:
        await post_model_error(run_id, thread["id"], "Executor", res)
        return False
    if res["limited"]:
        await post_limit(run_id, thread["id"], "Executor", res, loop=want_loop.get(run_id))  # not if he pressed Pause
        return False
    if crashed(res):
        if retry and want_loop.get(run_id):
            await asyncio.sleep(RETRY_WAIT)
        if retry and want_loop.get(run_id):  # once, continuing the same session; not if he pressed Pause meanwhile
            return await executor_step(run_id, thread, task, msg_id, fresh, retry=False)
        await post(run_id, thread["id"], "system",
                   "The Executor crashed" + ("" if retry else " twice") + ", so the run is paused. The round isn't "
                   f"counted, and Resume continues it.\n\n{res['text']}",
                   {"crash": True, "who": "executor", "usage": res.get("usage")})
        return False
    await set_run(run_id, round=n, executor_cut=None)
    # in a thread: on a big workspace `add -A` takes seconds, and the event loop also feeds every open page
    await asyncio.to_thread(git, ws, "add", "-A")
    out, code = await asyncio.to_thread(git, ws, "commit", "--allow-empty", "-m", f"sgc: round {n}")
    diffstat = (await asyncio.to_thread(git, ws, "diff", "--stat", "HEAD~1"))[0] if code == 0 else f"commit failed: {out}"
    new = sorted(f for f in os.listdir(shots) if att_path(ws, "screenshots", f)
                 and os.path.getmtime(os.path.join(shots, f)) >= started - 1)  # -1: coarse mtimes
    await post(run_id, thread["id"], "executor", res["text"],
               {"round": n, "diffstat": diffstat, "tools": res["tools"], "steps": res["steps"], "is_error": res["is_error"],
                "model": res["model"], "asked": run["executor_model"] or "",
                "usage": res.get("usage"), "new_session": resume is None,
                "attachments": [att_meta("screenshots", f) for f in new]})
    return True


async def drive(run_id):
    """The single driver per run. Loops while want_loop; otherwise only answers Aditya's pending messages."""
    thread = db.main_thread(run_id)
    try:
        while True:
            looping = want_loop.get(run_id)
            pending = pending_for_planner(run_id, thread["id"])
            # paused with only an executor report waiting: hold the review until Resume
            if pending and (looping or any(m["role"] != "executor" for m in pending)):
                status = await planner_step(run_id, thread, pending)
                if status == "ERROR":  # stop; the pending messages are still pending, so no hot retry loop
                    want_loop[run_id] = False
                    if looping:
                        await set_run(run_id, status="paused")
                    break
                continue
            if not looping:
                break
            last = db.one("SELECT * FROM messages WHERE thread_id=? AND role='planner' ORDER BY id DESC LIMIT 1",
                          thread["id"])
            status = last["meta"].get("status") if last else "NEED_ADITYA"
            if status != "CONTINUE":
                want_loop[run_id] = False
                if status == "DONE":
                    await post(run_id, thread["id"], "system", "Planner marked the work DONE.")
                    await set_run(run_id, status="done")
                else:
                    await post(run_id, thread["id"], "system", "Planner needs Aditya. Reply, then Resume.")
                    await set_run(run_id, status="paused")
                break
            run = db.get_run(run_id)
            if run["round"] - run["cap_base"] >= MAX_ROUNDS:  # a runaway guard, not an end: Resume grants MAX_ROUNDS more
                want_loop[run_id] = False
                await post(run_id, thread["id"], "system",
                           f"{MAX_ROUNDS} rounds since the last Resume; paused. Resume for {MAX_ROUNDS} more.")
                await set_run(run_id, status="paused")
                break
            if not await executor_step(run_id, thread, strip_status(last["content"]), last["id"],
                                       fresh=wants_fresh(last["content"])):
                want_loop[run_id] = False
                await set_run(run_id, status="paused")
                break
            if not want_loop.get(run_id):
                await post(run_id, thread["id"], "system", "Paused after executor step.")
    except Exception as e:
        want_loop[run_id] = False
        await post(run_id, thread["id"], "system", f"Driver error: {e!r}")
        await set_run(run_id, status="paused")
        traceback.print_exc()
    finally:
        if drivers.get(run_id) is asyncio.current_task():
            drivers.pop(run_id)
        if db.get_run(run_id)["status"] == "running":  # paused mid-step
            await set_run(run_id, status="paused")


def kick(run_id):
    if run_id not in drivers:
        drivers[run_id] = asyncio.create_task(drive(run_id))


# ---------- API ----------

class NewRun(BaseModel):
    workspace: str
    planner_model: str | None = None
    executor_model: str | None = None


class Mcp(BaseModel):
    servers: list[str]


class Rename(BaseModel):
    name: str


class Models(BaseModel):
    planner_model: str | None = None
    executor_model: str | None = None


def clean_model(v):
    v = (v or "").strip()
    if v and not MODEL_NAME_RE.fullmatch(v):
        raise HTTPException(400, f"not a model name: {v[:80]}")
    return v or None


class Att(BaseModel):
    file: str
    name: str = ""


class Msg(BaseModel):
    text: str = ""
    thread_id: int | None = None
    attachments: list[Att] = []


class Branch(BaseModel):
    message_id: int


class Close(BaseModel):
    note: str = ""


def need_run(run_id):
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(404, "no such run")
    return run


@app.get("/")
def index():
    return FileResponse(INDEX, headers={"Cache-Control": "no-cache"})  # revalidate, or a deploy leaves the old page cached


@app.get("/favicon.svg")
def favicon():  # a real URL, so Chrome's favicon cache stores it (data: icons left the old orange one cached)
    return FileResponse(os.path.join(ROOT, "frontend", "favicon.svg"), media_type="image/svg+xml")


@app.get("/api/config")
def config():
    return {"max_rounds": MAX_ROUNDS, "default_workspace": DEFAULT_WORKSPACE, "warning": startup_warning,
            "planner_rollover_tokens": PLANNER_ROLLOVER_TOKENS}


@app.get("/api/limits")
def get_limits():
    return limits


@app.get("/api/runs")
def list_runs():
    return db.all_("SELECT runs.*, (SELECT max(created_at) FROM messages WHERE run_id=runs.id) AS last_activity "
                   "FROM runs ORDER BY id DESC")


@app.post("/api/runs")
def create_run(body: NewRun):
    if not body.workspace.strip().strip('"'):  # abspath("") is the server's own folder
        raise HTTPException(400, "workspace is empty")
    ws = os.path.abspath(body.workspace.strip().strip('"'))
    os.makedirs(ws, exist_ok=True)
    if git(ws, "rev-parse", "--is-inside-work-tree")[1] != 0:
        git(ws, "init")
    gitignore = os.path.join(ws, ".gitignore")
    if not os.path.exists(gitignore):  # auto-commit uses add -A; keep caches and secrets out of history
        with open(gitignore, "w", encoding="utf-8") as f:
            f.write("__pycache__/\n*.pyc\nnode_modules/\n.env\n.venv/\ndist/\nbuild/\n.sgc/attachments/\n.sgc/screenshots/\n.sgc/logs/\n")
    if git(ws, "rev-parse", "HEAD")[1] != 0:  # HEAD~1 diffs need a base commit
        git(ws, "add", "-A")
        out, code = git(ws, "commit", "--allow-empty", "-m", "sgc: initial")
        if code:
            raise HTTPException(400, f"git commit failed in workspace: {out}")
    run_id = db.insert("INSERT INTO runs(workspace, created_at, planner_model, executor_model) VALUES(?,?,?,?)",
                       ws, db.now(), clean_model(body.planner_model), clean_model(body.executor_model))
    db.insert("INSERT INTO threads(run_id, kind) VALUES(?, 'main')", run_id)
    return db.get_run(run_id)


@app.get("/api/runs/{run_id}")
def get_run(run_id: int):
    run = need_run(run_id)
    threads = db.all_("SELECT * FROM threads WHERE run_id=?", run_id)
    return {"run": run, "threads": threads,
            "messages": db.all_("SELECT * FROM messages WHERE run_id=? ORDER BY id", run_id),
            "busy": run_id in drivers, "looping": bool(want_loop.get(run_id)), "services": services.listing(run_id),
            "speaking": {t["id"]: speaking[t["id"]] for t in threads if t["id"] in speaking}}


@app.post("/api/runs/{run_id}/attachments")
async def upload(run_id: int, request: Request, name: str = ""):
    """Raw file body (not multipart), so the size cap applies while it streams in."""
    ws = need_run(run_id)["workspace"]
    if int(request.headers.get("content-length") or 0) > ATT_MAX:
        raise HTTPException(413, "file is over 20MB")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > ATT_MAX:
            raise HTTPException(413, "file is over 20MB")
    ext = sniff(bytes(data[:12]))
    if not ext:
        raise HTTPException(415, "only PNG, JPG, WebP, GIF and PDF files can be attached")
    file = f"{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(sgc_dir(ws, "attachments"), file), "wb") as f:
        f.write(data)
    return att_meta("attachments", file, os.path.basename(name.replace("\\", "/"))[:120])


@app.get("/api/runs/{run_id}/files/{folder}/{file}")
def serve_file(run_id: int, folder: str, file: str):
    path = att_path(need_run(run_id)["workspace"], folder, file)
    if not path:
        raise HTTPException(404, "no such file")
    return FileResponse(path, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"})


@app.post("/api/runs/{run_id}/message")
async def message(run_id: int, body: Msg):
    ws = need_run(run_id)["workspace"]
    text = body.text.strip()
    if any(not att_path(ws, "attachments", a.file) for a in body.attachments):
        raise HTTPException(400, "unknown attachment")
    atts = [att_meta("attachments", a.file, a.name[:120]) for a in body.attachments]
    if not text and not atts:
        raise HTTPException(400, "empty message")
    thread = db.one("SELECT * FROM threads WHERE id=? AND run_id=?", body.thread_id, run_id) if body.thread_id \
        else db.main_thread(run_id)
    if not thread or thread["status"] != "open":
        raise HTTPException(400, "thread not open")
    if thread["kind"] == "main":
        await cancel_auto_resume(run_id)  # Aditya is taking over; don't resume behind his back
        await post(run_id, thread["id"], "aditya", text, {"attachments": atts} if atts else None)
        kick(run_id)  # a running driver picks it up as pending context
        return {"ok": True}
    if thread["id"] in busy_threads:
        raise HTTPException(409, "branch is still answering")
    busy_threads.add(thread["id"])
    await post(run_id, thread["id"], "aditya", text, {"attachments": atts} if atts else None)
    asyncio.create_task(branch_turn(run_id, thread, text + att_note(ws, atts, "Aditya attached")))
    return {"ok": True}


# ---------- services: the UI (login) and the Executor's helper (loopback + per-run token) ----------

class SvcStart(BaseModel):
    name: str
    command: str


async def svc_action(run_id, action, name, command=None):
    ws = need_run(run_id)["workspace"]
    try:
        if action == "start":
            return await services.start(run_id, ws, name, command)
        if action == "stop":
            return await services.stop(run_id, name)
        if action == "restart":
            return await services.restart(run_id, ws, name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    raise HTTPException(404, "unknown action")


def svc_logs(run_id, name, tail):
    if not services.get(run_id, name):
        raise HTTPException(404, f"no service named {name}")
    return {"name": name, "log": services.tail(need_run(run_id)["workspace"], name, max(1, min(tail, 5000)))}


@app.get("/api/runs/{run_id}/services")
def ui_services(run_id: int):
    need_run(run_id)
    return services.listing(run_id)


@app.get("/api/runs/{run_id}/services/{name}/logs")
def ui_svc_logs(run_id: int, name: str, tail: int = 200):
    return svc_logs(run_id, name, tail)


@app.post("/api/runs/{run_id}/services/{name}/{action}")
async def ui_svc_action(run_id: int, name: str, action: str):
    if action not in ("stop", "restart"):
        raise HTTPException(404, "unknown action")
    return await svc_action(run_id, action, name)


def token_run(request: Request):
    run_id = svc_tokens.get(request.headers.get("x-sgc-token", ""))
    if run_id is None:
        raise HTTPException(403, "bad or missing SGC_RUN_TOKEN")
    return run_id


@app.get("/svc/status")
def helper_status(request: Request):
    return services.listing(token_run(request))


@app.get("/svc/logs/{name}")
def helper_logs(name: str, request: Request, tail: int = 100):
    return svc_logs(token_run(request), name, tail)


@app.post("/svc/start")
async def helper_start(body: SvcStart, request: Request):
    return await svc_action(token_run(request), "start", body.name, body.command)


@app.post("/svc/{action}/{name}")
async def helper_action(action: str, name: str, request: Request):
    if action not in ("stop", "restart"):
        raise HTTPException(404, "unknown action")
    return await svc_action(token_run(request), action, name)


@app.get("/api/runs/{run_id}/mcp")
def get_mcp(run_id: int):
    """Names only: definitions can hold tokens."""
    run = need_run(run_id)
    return {"available": sorted(mcp_available(run["workspace"])), "enabled": json.loads(run["mcp_servers"] or "[]")}


@app.post("/api/runs/{run_id}/mcp")
async def set_mcp(run_id: int, body: Mcp):
    """The Executor loads these from its next turn; none by default."""
    run = need_run(run_id)
    if unknown := set(body.servers) - set(mcp_available(run["workspace"])):
        raise HTTPException(400, f"no MCP server named {', '.join(sorted(unknown))[:200]}")
    await set_run(run_id, mcp_servers=json.dumps(sorted(set(body.servers))) if body.servers else None)
    return {"ok": True}


class Bypass(BaseModel):
    bypass: bool


@app.post("/api/runs/{run_id}/bypass")  # before the catch-all /{action} route
async def set_bypass(run_id: int, body: Bypass):
    """Executor permission mode, from its next turn: bypass (allow everything) or ask for anything off the allowlist."""
    need_run(run_id)
    await set_run(run_id, executor_bypass=int(body.bypass))
    return {"ok": True}


class Permission(BaseModel):
    id: str
    decision: str


@app.post("/api/runs/{run_id}/permission")  # before the catch-all /{action} route
async def answer_permission(run_id: int, body: Permission):
    need_run(run_id)
    if body.decision not in ("allow", "always", "deny"):
        raise HTTPException(400, "decision must be allow, always or deny")
    fut = perm_waits.get(body.id)
    if not fut or fut.done():
        raise HTTPException(409, "That request is no longer waiting")
    fut.set_result(body.decision)
    return {"ok": True}


@app.post("/api/runs/{run_id}/rename")  # before the catch-all /{action} route
async def rename(run_id: int, body: Rename):
    need_run(run_id)
    await set_run(run_id, name=body.name.strip()[:100] or None)  # blank = back to the folder name
    return {"ok": True}


@app.post("/api/runs/{run_id}/models")
async def set_models(run_id: int, body: Models):
    """Both fields are always sent; empty = the CLI default. Takes effect from each agent's next turn."""
    need_run(run_id)
    await set_run(run_id, planner_model=clean_model(body.planner_model), executor_model=clean_model(body.executor_model))
    return {"ok": True}


FOR_MAIN = re.compile(r"^[ \t>*_]*FOR MAIN[*_]*:[*_]*[ \t]*", re.M | re.I)


def branch_note(run):
    # every turn, not just the first: a forked Planner otherwise drifts back to acting as the main loop
    return (f"[Side thread, away from the main thread. Main loop: {run['status']}, round {run['round']}. "
            f"Nothing you write here reaches the Executor by itself. When Aditya agrees on changes to the build, "
            f"end your reply with a line `FOR MAIN:` followed by those changes in full; they are passed to the main "
            f"Planner, which folds them into the Executor's next instruction. Only add it for newly agreed changes. "
            f"No STATUS line needed here.]\n\n")


def for_main(text):
    """The agreed changes after the last `FOR MAIN:` line of a side-thread reply, or None."""
    parts = FOR_MAIN.split(text)
    return (parts[-1].strip() or None) if len(parts) > 1 else None


async def branch_turn(run_id, thread, text):
    try:
        run = db.get_run(run_id)
        prompt, resume, fork, seeded = f"Aditya: {text}", thread["planner_session"], False, False
        if not resume:  # first turn: fork the main planner so the side thread doesn't pollute it
            parent = db.one("SELECT * FROM messages WHERE id=?", thread["parent_message_id"])
            prompt = f"Aditya clicked this {parent['role']} message to ask about it:\n\n> {parent['content'][:4000]}\n\n{prompt}"
            if planner_cold(run):  # a fork of a cold session re-writes all of it too: fresh session, same seed
                prompt, seeded = planner_seed(run) + prompt, True
            else:
                resume, fork = run["planner_session"], True
        res = await agent_turn(run_id, thread["id"], "planner", branch_note(run) + prompt, resume=resume, fork=fork)
        if res["session_id"] and not (seeded and (res["is_error"] or res["limited"] or res["model_error"])):
            db.conn.execute("UPDATE threads SET planner_session=? WHERE id=?", (res["session_id"], thread["id"]))
        if res["model_error"]:
            await post_model_error(run_id, thread["id"], "Planner", res)
        elif res["limited"]:
            await post_limit(run_id, thread["id"], "Planner", res)
        else:
            await post(run_id, thread["id"], "planner", res["text"],
                       {"tools": res["tools"], "model": res["model"], "asked": run["planner_model"] or "", "usage": res.get("usage")})
            if changes := for_main(res["text"]):
                await post(run_id, db.main_thread(run_id)["id"], "aditya",
                           f"(agreed in a side thread) Fold this into the Executor's next instruction:\n\n{changes}")
                kick(run_id)  # a running loop takes it with the next review; a paused Planner acknowledges it now
                await post(run_id, thread["id"], "system", "Sent to the main Planner for the next instruction.")
    except Exception as e:  # a background task: without this the failure is silent and the thread just goes quiet
        traceback.print_exc()
        await post(run_id, thread["id"], "system", f"Side thread turn failed. Ask again to retry.\n\n{e!r}")
    finally:
        busy_threads.discard(thread["id"])


@app.post("/api/runs/{run_id}/branches")
async def branch(run_id: int, body: Branch):
    need_run(run_id)
    if not db.one("SELECT id FROM messages WHERE id=? AND run_id=?", body.message_id, run_id):
        raise HTTPException(404, "no such message")
    tid = db.insert("INSERT INTO threads(run_id, kind, parent_message_id) VALUES(?, 'branch', ?)",
                    run_id, body.message_id)
    thread = db.one("SELECT * FROM threads WHERE id=?", tid)
    await broadcast(t="thread", thread=thread)
    return thread


@app.post("/api/threads/{thread_id}/close")
async def close_thread(thread_id: int, body: Close):
    thread = db.one("SELECT * FROM threads WHERE id=? AND kind='branch'", thread_id)
    if not thread:
        raise HTTPException(404, "no such branch")
    db.conn.execute("UPDATE threads SET status='closed' WHERE id=?", (thread_id,))
    await broadcast(t="thread", thread={**thread, "status": "closed"})
    if body.note.strip():
        await message(thread["run_id"], Msg(text=f"(note from side thread) {body.note.strip()}"))
    return {"ok": True}


@app.post("/api/runs/{run_id}/{action}")
async def control(run_id: int, action: str):
    run = need_run(run_id)
    main = db.main_thread(run_id)
    if action in ("start", "resume"):
        if want_loop.get(run_id):
            raise HTTPException(409, "already running")
        await cancel_auto_resume(run_id)
        await set_run(run_id, cap_base=db.get_run(run_id)["round"])  # Aditya's press restarts the round count
        if action == "start":
            await post(run_id, main["id"], "system",
                       "Aditya pressed Start. Write the first instruction for the Executor now.", {"to_planner": True})
        await resume_loop(run_id)
    elif action == "cancel_auto":
        await cancel_auto_resume(run_id)
        await post(run_id, main["id"], "system", "Auto-resume cancelled; Resume when you're ready.")
    elif action == "pause":
        if run["status"] != "running":
            raise HTTPException(409, "not running")
        want_loop[run_id] = False
        await post(run_id, main["id"], "system", "Pause requested; stopping after the current step.")
    elif action == "stop":
        await cancel_auto_resume(run_id)
        want_loop[run_id] = False
        for p in procs.pop(run_id, set()):
            if p.returncode is None:
                kill_tree(p.pid)
        task = drivers.pop(run_id, None)
        if task:
            task.cancel()
        await services.stop_all(run_id)
        jobs.kill(run_id)  # anything else the agents left running, orphans included
        await post(run_id, main["id"], "system", "Stopped by Aditya. Services and leftover processes were stopped too.")
        await set_run(run_id, status="stopped")
    elif action in ("archive", "unarchive"):
        await set_run(run_id, archived=int(action == "archive"))
    elif action == "delete":
        # only the app's record goes; the workspace folder and its git history are never touched
        threads = [t["id"] for t in db.all_("SELECT id FROM threads WHERE run_id=?", run_id)]
        if run["status"] == "running" or run_id in drivers or busy_threads & set(threads):
            raise HTTPException(409, "an agent is still working on this run; stop it first")
        await cancel_auto_resume(run_id)
        await services.stop_all(run_id, forget=True)
        jobs.kill(run_id)
        db.conn.execute("DELETE FROM messages WHERE run_id=?", (run_id,))
        db.conn.execute("DELETE FROM threads WHERE run_id=?", (run_id,))
        db.conn.execute("DELETE FROM runs WHERE id=?", (run_id,))
        await broadcast(t="run_deleted", run_id=run_id)
    else:
        raise HTTPException(404, "unknown action")
    return {"ok": True}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    sockets.add(ws)
    try:
        while True:
            await ws.receive_text()  # client doesn't send anything meaningful; this just detects disconnect
    except WebSocketDisconnect:
        pass
    finally:
        sockets.discard(ws)


if __name__ == "__main__":
    # No reload: reload mode can swap in the selector loop, which can't spawn subprocesses on Windows.
    uvicorn.run(app, host="127.0.0.1", port=PORT)
