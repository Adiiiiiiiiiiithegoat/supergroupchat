"""Drives the `claude` CLI headless: one subprocess per turn, stream-json parsed line by line."""
import asyncio
import contextlib
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLANNER_PROMPT = os.path.join(ROOT, "prompts", "planner.md")
EXECUTOR_PROMPT = os.path.join(ROOT, "prompts", "executor.md")

# Keep Aditya's user-level ~/.claude/CLAUDE.md out of agent sessions; the workspace's own CLAUDE.md still loads.
# --setting-sources doesn't do this in 2.1.316 (tested); claudeMdExcludes via --settings does.
USER_CLAUDE_MD = os.path.expanduser("~/.claude/CLAUDE.md")
AGENT_SETTINGS = os.path.join(ROOT, "data", "agent-settings.json")
with open(AGENT_SETTINGS, "w", encoding="utf-8") as f:
    json.dump({"claudeMdExcludes": [USER_CLAUDE_MD.replace("\\", "/")]}, f)

# No MCP servers unless a run enables some: --strict-mcp-config ignores user, project, plugin and claude.ai servers
# (2.1.317, tested: init mcp_servers == []), so a broken one (Neon) can't slow or clutter agent turns.
NO_MCP = os.path.join(ROOT, "data", "mcp-none.json")
with open(NO_MCP, "w", encoding="utf-8") as f:
    json.dump({"mcpServers": {}}, f)
# per-turn MCP configs hold tokens and are deleted after the turn, unless the server was killed mid-turn (stop.bat)
for _f in glob.glob(os.path.join(ROOT, "data", "mcp-*.json")):
    if _f != NO_MCP:
        with contextlib.suppress(OSError):
            os.remove(_f)


def mcp_available(ws):
    """Servers a run can enable: name -> definition, from ~/.claude.json (user scope, then this workspace's local
    scope) and <ws>/.mcp.json. Later sources win, like Claude Code's local > project > user."""
    same = lambda p: os.path.normcase(os.path.normpath(p)) == os.path.normcase(os.path.normpath(ws))
    user, local, project = {}, {}, {}
    try:
        with open(os.path.expanduser("~/.claude.json"), encoding="utf-8") as f:
            j = json.load(f)
        user = j.get("mcpServers") or {}
        local = next((v.get("mcpServers") or {} for k, v in (j.get("projects") or {}).items() if same(k)), {})
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(ws, ".mcp.json"), encoding="utf-8") as f:
            project = json.load(f).get("mcpServers") or {}
    except (OSError, ValueError):
        pass
    return {**user, **project, **local}


def mcp_rule(name):
    """allowedTools rule for every tool of a server (tool names are mcp__<name>__<tool>, name normalised)."""
    return "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", name)


def shell_rules(*cmds):
    # On Windows the agents often pick the PowerShell tool over Bash, so allow both.
    return [f"{tool}({c}:*)" for tool in ("Bash", "PowerShell") for c in cmds]


# --append-system-prompt-file isn't in `claude --help` but works (2.1.316); the .cmd shim would cut a
# multi-line --append-system-prompt at the first newline. Prompt text goes via stdin for the same reason.
COMMON = ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
          "--settings", AGENT_SETTINGS, "--strict-mcp-config"]
# Planner: anything outside its read-only allowlist is denied outright.
PLANNER_FLAGS = [
    "--permission-prompts", "none",
    "--append-system-prompt-file", PLANNER_PROMPT,
    "--disallowedTools", "Edit", "Write", "NotebookEdit", "Monitor",
    "--allowedTools", "Read", "Glob", "Grep", "WebSearch", "WebFetch",
    *shell_rules("git diff", "git log", "git status", "git show"),
]
# Executor: like Aditya's terminal. The allowlist runs without asking; anything else is sent to us as a
# can_use_tool control_request (stream-json in, `--permission-prompt-tool stdio`, 2.1.325, tested) and Aditya decides.
EXECUTOR_FLAGS = [
    "--input-format", "stream-json", "--permission-prompts", "host", "--permission-prompt-tool", "stdio",
    "--append-system-prompt-file", EXECUTOR_PROMPT,
    # Monitor wakes the model on every output line, re-reading the whole context each time (chessy: ~30 wakeups x 400k)
    # ScheduleWakeup/CronCreate end the turn expecting to be woken later, which a one-shot `claude -p` never is: the
    # round came back as just "I'll check every 10 minutes".
    "--disallowedTools", "Monitor", "ScheduleWakeup", "CronCreate",
    "--allowedTools", "Read", "Edit", "Write", "Glob", "Grep",
    *shell_rules("git status", "git diff", "git log", "git show", "python", "py", "pip",
                 "pytest", "npm", "npx", "node", "ls", "mkdir", "cat",
                 "vercel", "neonctl", "neon", "curl"),  # cloud CLIs: Aditya logs in once in his own terminal
]

STATUS_RE = re.compile(r"STATUS:\W*(CONTINUE|DONE|NEED_ADITYA)")
# 2.1.317: unknown name -> 404 "There's an issue with the selected model (x)"; a model the plan doesn't include ->
# 429 "You're out of usage credits. Switch to another model" with rate_limit errorCode credits_required.
MODEL_ERR_RE = re.compile(r"issue with the selected model|switch to another model|unrecognized_model", re.I)
# what --model accepts; strict because `claude` is a .cmd shim and cmd.exe re-parses its arguments
MODEL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}")
LIMIT_RE = re.compile(r"(usage|rate)[ _-]?limit|hit your (usage )?limit|limit (reached|exceeded)", re.I)


def model_error(result, rate_info, text):
    """True if the turn failed because of the chosen model (unknown, or not on the plan): don't retry it."""
    if result is not None and not result.get("is_error"):
        return False
    return bool(MODEL_ERR_RE.search(text or "")) or (rate_info or {}).get("errorCode") == "credits_required"


def usage_limit(result, rate_info, text):
    """None if the turn wasn't stopped by a usage/rate limit, else {"resets_at": unix ts or None}."""
    rejected = (rate_info or {}).get("status") == "rejected"
    is_error = result is None or bool(result.get("is_error"))
    if rejected or (is_error and ((result or {}).get("api_error_status") == 429 or LIMIT_RE.search(text or ""))):
        return {"resets_at": (rate_info or {}).get("resetsAt")}
    return None


def parse_status(text):
    """Last STATUS line wins; missing status is treated as NEED_ADITYA (safe stop)."""
    found = STATUS_RE.findall(text or "")
    return found[-1] if found else "NEED_ADITYA"


# The Planner's line for "unrelated task: give the Executor a clean session" (old rounds would be dead weight)
FRESH_RE = re.compile(r"^\W*EXECUTOR:\W*FRESH\W*$", re.I | re.M)


def wants_fresh(text):
    return bool(FRESH_RE.search(text or ""))


# The one-line gist both agents end with, shown when Aditya folds the chat. Only counted among the last 3 non-empty
# lines, so a "SUMMARY:" heading in the body of a message is left alone.
SUMMARY_RE = re.compile(r"^[\W_]*SUMMARY:[*_\s]*(.+?)[*_\s]*$")


def summary_line(text):
    """(line index, summary) of the closing SUMMARY: line, or (None, None)."""
    lines = (text or "").splitlines()
    for i in reversed([n for n, l in enumerate(lines) if l.strip()][-3:]):
        if m := SUMMARY_RE.match(lines[i]):
            return i, m.group(1)[:200]
    return None, None


def parse_summary(text):
    return summary_line(text)[1]


def strip_status(text):
    """The instruction as the Executor gets it: no STATUS, FRESH or SUMMARY line."""
    drop = summary_line(text)[0]
    return "\n".join(l for n, l in enumerate(text.splitlines())
                     if n != drop and not STATUS_RE.search(l) and not FRESH_RE.search(l)).strip()


def context_tokens(u):
    """Input tokens of one call (its context size), or of a whole turn when given the result's summed usage."""
    u = u or {}
    return u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)


async def send(proc, obj):
    proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
    await proc.stdin.drain()


def always_rule(req):
    """The CLI's own "don't ask again" suggestion (a rule saved to the workspace's .claude/settings.local.json)."""
    return next((s for s in req.get("permission_suggestions") or [] if s.get("type") == "addRules"), None)


def permission_answer(req, decision):
    if decision not in ("allow", "always"):
        return {"behavior": "deny", "message": "Aditya denied this. Don't retry it; do without it or explain in your "
                                              "report what you needed and why."}
    out = {"behavior": "allow", "updatedInput": req.get("input") or {}}
    if decision == "always" and (rule := always_rule(req)):
        out["updatedPermissions"] = [rule]
    return out


def tool_summary(block):
    inp = block.get("input") or {}
    detail = next((str(inp[k]) for k in ("command", "file_path", "pattern", "path", "description") if k in inp),
                  json.dumps(inp))
    return f"{block.get('name')}: {detail[:160]}"


def claude_exe():
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("`claude` not found on PATH")
    return exe


on_limits = None  # async callback(rate_limit_info), set by main: every turn, pings included, reports the plan's usage


async def wait_for_claude(tries=60):
    """claude_exe(), waiting out Claude Code's auto-update, which removes the program for 10-15 s."""
    while not shutil.which("claude") and tries > 0:
        tries -= 1
        await asyncio.sleep(1)
    return claude_exe()


def kill_tree(pid):
    # claude on Windows is a .cmd shim; terminate() alone would orphan the real process.
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)


async def run_turn(role, prompt, cwd, *, resume=None, fork=False, on_text=None, on_delta=None, on_tool=None, on_proc=None,
                   on_session=None, env=None, model=None, mcp=None, on_permission=None, bypass=False):
    """Run one agent turn. Returns {text, session_id, is_error, tools, limited}.
    mcp: names of MCP servers to load (Executor only; the Planner stays read-only and gets none).
    on_permission(request) -> "allow" | "always" | "deny": asked for each Executor tool call outside its allowlist;
    without it those calls are denied.
    on_session(session_id): called as soon as the session exists, so a turn that gets cut off can be continued.
    bypass: Executor runs in bypassPermissions (everything allowed, like Aditya's terminal) instead of acceptEdits."""
    exe = await wait_for_claude()
    servers = {n: d for n, d in mcp_available(cwd).items() if n in mcp} if role == "executor" and mcp else {}
    mcp_cfg = NO_MCP
    if servers:  # a per-turn file: definitions can hold tokens, so it's deleted after the turn
        fd, mcp_cfg = tempfile.mkstemp(prefix="mcp-", suffix=".json", dir=os.path.dirname(NO_MCP))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": servers}, f)
    # mcp rules extend the role's --allowedTools list (its last flag); --mcp-config takes exactly one file here
    args = [exe, *COMMON, *(PLANNER_FLAGS if role == "planner" else EXECUTOR_FLAGS),
            *map(mcp_rule, servers), "--mcp-config", mcp_cfg]
    if role == "executor":  # Monitor stays disallowed either way (--disallowedTools applies in bypass too, tested)
        args += ["--permission-mode", "bypassPermissions" if bypass else "acceptEdits"]
    if resume:
        args += ["--resume", resume] + (["--fork-session"] if fork else [])
    if model:
        assert MODEL_NAME_RE.fullmatch(model), model
        args += ["--model", model]
    # Pro login only, never API billing. Compact at ~200k like a normal terminal session: 1M-context models
    # otherwise grow to 900k and re-read all of it every call.
    env = {**{k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"},
           "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
           "BASH_MAX_TIMEOUT_MS": "1800000",  # one command may wait 30 min for a long job, instead of polling every 10
           **(env or {})}
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, limit=64 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except BaseException:
        if mcp_cfg != NO_MCP:
            os.remove(mcp_cfg)
        raise
    if on_proc:
        on_proc(proc)
    result, rate_info, tools, version, used_model, mcp_status, ctx = None, None, [], None, None, [], 0
    started = False
    stderr_task = asyncio.create_task(proc.stderr.read())
    try:
        streaming_in = role == "executor"  # stdin stays open for permission answers until the result
        with contextlib.suppress(OSError):  # it exited before reading the prompt (bad flag?); stderr below says why
            if streaming_in:
                await send(proc, {"type": "user", "message": {"role": "user", "content": prompt}})
            else:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
        async for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "control_request":
                req = ev.get("request") or {}
                if req.get("subtype") == "can_use_tool":
                    decision = await on_permission(req) if on_permission else "deny"
                    answer = {"subtype": "success", "request_id": ev["request_id"], "response": permission_answer(req, decision)}
                else:  # nothing else is asked of a host here; answer so the CLI never waits on us
                    answer = {"subtype": "error", "request_id": ev["request_id"], "error": "not supported by sgc"}
                await send(proc, {"type": "control_response", "response": answer})
            elif ev.get("type") == "stream_event":  # token chunks; the full block still arrives as "assistant"
                d = ev["event"].get("delta") or {}
                if d.get("type") == "text_delta" and on_delta and not ev.get("parent_tool_use_id"):
                    await on_delta(d["text"])
            elif ev.get("type") == "assistant":
                if ev["message"].get("model", "<synthetic>") != "<synthetic>" and not ev.get("parent_tool_use_id"):
                    used_model = ev["message"]["model"]  # what actually answered (subagents excluded)
                    ctx = context_tokens(ev["message"].get("usage")) or ctx
                for block in ev["message"].get("content", []):
                    if block.get("type") == "text" and block.get("text") and on_text:
                        await on_text(block["text"])
                    elif block.get("type") == "tool_use":
                        tools.append(tool_summary(block))
                        if on_tool:
                            await on_tool(tools[-1])
            elif ev.get("type") == "system" and ev.get("subtype") == "init":
                started = True
                version = ev.get("claude_code_version")
                mcp_status = ev.get("mcp_servers") or []
                if on_session and ev.get("session_id"):
                    await on_session(ev["session_id"])
            elif ev.get("type") == "rate_limit_event":
                rate_info = ev.get("rate_limit_info")
                if on_limits and rate_info:
                    await on_limits(rate_info)
            elif ev.get("type") == "result":
                result = ev
                if streaming_in:
                    proc.stdin.close()  # end of input: the CLI exits after the result
        await proc.wait()
    finally:
        if proc.returncode is None:
            kill_tree(proc.pid)
        if mcp_cfg != NO_MCP:
            os.remove(mcp_cfg)
    err = (await stderr_task).decode("utf-8", "replace").strip()
    if result is None:
        text = f"[{role} exited with code {proc.returncode} and no result]\n{err[-2000:]}"
    else:
        text = result.get("result") or ""
    bad_model = model_error(result, rate_info, text + err)
    u = (result or {}).get("usage") or {}
    written = u.get("cache_creation_input_tokens", 0)  # billed at 2x input; a big number here is a cold re-write
    return {"text": text, "session_id": (result or {}).get("session_id"), "is_error": result is None or bool(result.get("is_error")),
            "tools": tools, "limited": None if bad_model else usage_limit(result, rate_info, text),
            "started": started,  # False: claude itself never got going (e.g. replaced by an update that moment)
            "no_session": "No conversation found with session ID" in err,  # --resume of a session that isn't on disk
            "model_error": bad_model, "model": used_model, "version": version,
            "mcp_servers": mcp_status, "usage": {"ctx": ctx, "read": context_tokens(u) - written, "written": written,
                                                  "out": u.get("output_tokens", 0)}}


SELFCHECK_PROMPT = """Startup self-check. Do not use any tools; answer from the CLAUDE.md contents already in your context.
Line 1: the self-check marker from the workspace CLAUDE.md, verbatim, or NONE.
Line 2: USER_CLAUDE_MD=YES if your context includes the contents of a user-level CLAUDE.md (the one in the \
user's home .claude folder, the user's private global instructions), otherwise USER_CLAUDE_MD=NO.
Line 3: only if YES, the first line of that user-level file, verbatim."""


def selfcheck_verdict(text, marker, user_first_line):
    """None if the exclusion held, else a warning."""
    if marker not in text:
        return "CLAUDE.md self-check was inconclusive: the agent didn't echo the workspace CLAUDE.md marker."
    if "USER_CLAUDE_MD=YES" in text or user_first_line in text:
        return "Your user-level ~/.claude/CLAUDE.md is loading into agent sessions (claudeMdExcludes stopped working?)."
    if "USER_CLAUDE_MD=NO" not in text:
        return "CLAUDE.md self-check was inconclusive: no USER_CLAUDE_MD answer."
    return None


async def check_claude_md_exclusion():
    """One real planner turn in a temp folder with the normal flags. Returns (warning or None, CLI version)."""
    try:
        with open(USER_CLAUDE_MD, encoding="utf-8") as f:
            first_line = next(l.strip() for l in f if l.strip())
    except (FileNotFoundError, StopIteration):
        return None, "not checked (no user CLAUDE.md)"
    marker = f"SGC-SELFCHECK-{uuid.uuid4().hex[:12]}"
    tmp = tempfile.mkdtemp(prefix="sgc-selfcheck-")
    try:
        with open(os.path.join(tmp, "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write(f"Self-check marker: {marker}\n")
        res = await run_turn("planner", SELFCHECK_PROMPT, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if res["is_error"]:
        return f"CLAUDE.md self-check errored: {res['text'][:300]}", res["version"] or "unknown"
    return selfcheck_verdict(res["text"], marker, first_line), res["version"] or "unknown"


if __name__ == "__main__":
    assert parse_status("do X\n\nSTATUS: CONTINUE") == "CONTINUE"
    assert parse_status("**STATUS: DONE**") == "DONE"
    assert parse_status("STATUS: CONTINUE\nactually\nSTATUS: NEED_ADITYA") == "NEED_ADITYA"
    assert parse_status("no status here") == "NEED_ADITYA"
    assert strip_status("Edit hello.py\nSTATUS: CONTINUE") == "Edit hello.py"
    assert tool_summary({"name": "Bash", "input": {"command": "git status"}}) == "Bash: git status"
    ok = {"is_error": False}
    assert usage_limit(ok, {"status": "allowed", "resetsAt": 1}, "fine") is None
    assert usage_limit(ok, {"status": "rejected", "resetsAt": 1}, "") == {"resets_at": 1}
    assert usage_limit({"is_error": True, "api_error_status": 429}, None, "x") == {"resets_at": None}
    assert usage_limit({"is_error": True}, None, "You've hit your limit · resets 3pm") is not None
    assert usage_limit({"is_error": True}, None, "Claude AI usage limit reached|1700000000") is not None
    assert usage_limit({"is_error": True}, None, "API Error: 500 overloaded") is None
    assert usage_limit(ok, None, "we should add rate limiting to the API") is None  # normal text, not an error
    assert wants_fresh("Build the login page.\nEXECUTOR: FRESH\nSTATUS: CONTINUE") and wants_fresh("**EXECUTOR: FRESH**")
    assert not wants_fresh("Keep the executor: fresh eyes help") and not wants_fresh("EXECUTOR: FRESH start later")
    assert strip_status("Do X.\nEXECUTOR: FRESH\nSTATUS: CONTINUE") == "Do X."
    assert parse_summary("Do X.\n\nSUMMARY: Asked for X.\nSTATUS: CONTINUE") == "Asked for X."
    assert parse_summary("Did X.\n**SUMMARY:** Added X; tests pass.") == "Added X; tests pass."
    assert parse_summary("SUMMARY: early heading\na\nb\nc\nSTATUS: DONE") is None  # body text, not the closing line
    assert parse_summary("## Summary\nall good") is None
    assert strip_status("Do X.\nSUMMARY: Asked for X.\nEXECUTOR: FRESH\nSTATUS: CONTINUE") == "Do X."
    assert strip_status("SUMMARY: keep\nDo X.\nmore\nand more\nSTATUS: CONTINUE").startswith("SUMMARY: keep")
    rule = {"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "mkdir x"}], "behavior": "allow"}
    req = {"input": {"command": "mkdir x"}, "permission_suggestions": [{"type": "addDirectories"}, rule]}
    assert permission_answer(req, "allow") == {"behavior": "allow", "updatedInput": {"command": "mkdir x"}}
    assert permission_answer(req, "always")["updatedPermissions"] == [rule]
    assert permission_answer(req, "deny")["behavior"] == permission_answer(req, None)["behavior"] == "deny"
    unknown = "There's an issue with the selected model (nope). It may not exist or you may not have access to it."
    assert model_error({"is_error": True, "api_error_status": 404}, None, unknown)
    credits = {"status": "rejected", "resetsAt": 1, "errorCode": "credits_required"}
    assert model_error({"is_error": True, "api_error_status": 429}, credits, "You're out of usage credits.")
    assert not model_error({"is_error": True}, {"status": "rejected", "resetsAt": 1}, "You've hit your limit")
    assert not model_error({"is_error": False}, None, "we could switch to another model later")  # normal text
    for ok_name in ("opus", "claude-sonnet-5-5", "claude-opus-5-5[1m]"):
        assert MODEL_NAME_RE.fullmatch(ok_name)
    for bad in ("", "-x", "--dangerously-skip-permissions", "opus & calc", "a b", "opus\n", "x" * 81):
        assert not MODEL_NAME_RE.fullmatch(bad), bad
    assert mcp_rule("claude.ai Gmail") == "mcp__claude_ai_Gmail" and mcp_rule("Neon") == "mcp__Neon"
    m, first = "SGC-SELFCHECK-abc", "# Public API lookup"
    assert selfcheck_verdict(f"{m}\nUSER_CLAUDE_MD=NO\nSTATUS: NEED_ADITYA", m, first) is None
    assert "loading" in selfcheck_verdict(f"{m}\nUSER_CLAUDE_MD=YES\n{first}", m, first)
    assert "loading" in selfcheck_verdict(f"{m}\nUSER_CLAUDE_MD=NO\n{first}", m, first)  # quoted it anyway
    assert "inconclusive" in selfcheck_verdict("NONE\nUSER_CLAUDE_MD=NO", m, first)
    assert "inconclusive" in selfcheck_verdict(f"{m}\nnot sure", m, first)
    print("ok")
