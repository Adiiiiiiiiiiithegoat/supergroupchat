"""Named long-running processes per run (dev servers, watchers, databases) that outlive agent turns.

Each runs `cmd /c <command>` in the workspace, inside the run's job (jobs.py). Output goes through a pipe to
<workspace>/.sgc/logs/<name>.log (rotated to .log.1 past 5MB) and live to the UI. Rows stay in the db, so services
that were running when the server stopped are started again by restart_all() at startup.
"""
import asyncio
import os
import re
import subprocess
import time

from . import db, jobs
from .agents import kill_tree

ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")  # ponytail: CSI only; a sequence split across reads leaks through
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
LOG_MAX = 5 * 1024 * 1024
SGC_IGNORED = ("attachments", "screenshots", "logs")  # folders under <workspace>/.sgc/
db.conn.executescript("""
CREATE TABLE IF NOT EXISTS services(
  run_id INTEGER NOT NULL REFERENCES runs(id), name TEXT NOT NULL, command TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('running','stopped','exited')), pid INTEGER, exit_code INTEGER,
  started_at REAL, PRIMARY KEY(run_id, name));
""")
procs: dict[tuple, asyncio.subprocess.Process] = {}  # (run_id, name) -> live process
notify = None  # async fn(**event), set by main (its websocket broadcast)


def sgc_dir(ws, folder):
    d = os.path.join(ws, ".sgc", folder)
    os.makedirs(d, exist_ok=True)
    # workspaces whose .gitignore predates .sgc/ still keep these out of auto-commits
    ignore = os.path.join(ws, ".sgc", ".gitignore")
    have = open(ignore, encoding="utf-8").read().split() if os.path.exists(ignore) else []
    if missing := [f"{x}/" for x in SGC_IGNORED if f"{x}/" not in have]:
        with open(ignore, "a", encoding="utf-8") as f:
            f.write("".join(f"{x}\n" for x in missing))
    return d


def log_path(ws, name):
    return os.path.join(ws, ".sgc", "logs", f"{name}.log")


def get(run_id, name):
    return db.one("SELECT * FROM services WHERE run_id=? AND name=?", run_id, name)


def listing(run_id):
    return db.all_("SELECT * FROM services WHERE run_id=? ORDER BY name", run_id)


async def _changed(run_id, name):
    if notify:
        await notify(t="svc", run_id=run_id, svc=get(run_id, name) or {"run_id": run_id, "name": name, "status": "gone"})


def tail(ws, name, n=200):
    path = log_path(ws, name)
    if not os.path.exists(path):
        return ""
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 256 * 1024))  # ponytail: last 256KB is plenty for any sane tail
        lines = f.read().decode("utf-8", "replace").splitlines()
    return "\n".join(lines[-n:]).strip("\n")


async def _pump(run_id, name, proc, ws):
    """Copy output to the log (rotating) and the UI; record the exit."""
    path = log_path(ws, name)
    f = open(path, "ab")
    try:
        while chunk := await proc.stdout.read(8192):
            chunk = ANSI_RE.sub(b"", chunk)  # colour codes are noise in the panel and in the Executor's log reads
            if f.tell() + len(chunk) > LOG_MAX:
                f.close()
                try:
                    os.replace(path, path + ".1")
                except OSError:
                    pass  # someone has the log open (Windows); keep appending: a dead pump would block the service's output
                f = open(path, "ab")
            f.write(chunk)
            f.flush()
            if notify:
                await notify(t="svc_log", run_id=run_id, name=name, text=chunk.decode("utf-8", "replace"))
        code = await proc.wait()
        f.write(f"\n[sgc] exited with code {code}\n".encode())
    finally:
        f.close()
    if procs.get((run_id, name)) is proc:
        procs.pop((run_id, name))
    row = get(run_id, name)
    if row and row["status"] == "running" and row["pid"] == proc.pid:  # not a stop/restart we asked for
        db.conn.execute("UPDATE services SET status='exited', exit_code=? WHERE run_id=? AND name=?", (code, run_id, name))
        await _changed(run_id, name)


async def start(run_id, ws, name, command):
    if not NAME_RE.fullmatch(name):
        raise ValueError("service names are letters, digits, - and _ (max 40)")
    if not command.strip():
        raise ValueError("no command")
    if (run_id, name) in procs:
        raise ValueError(f"{name} is already running; restart or stop it first")
    sgc_dir(ws, "logs")
    with open(log_path(ws, name), "ab") as f:
        f.write(f"\n[sgc] {time.strftime('%Y-%m-%d %H:%M:%S')} starting: {command}\n".encode())
    # own process group: a Ctrl+C in the server's console must not end services (they'd count as exited, not
    # restarted on the next start)
    proc = await asyncio.create_subprocess_shell(command, cwd=ws, stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                 creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    jobs.assign(run_id, proc.pid)
    procs[(run_id, name)] = proc
    db.conn.execute("INSERT OR REPLACE INTO services(run_id, name, command, status, pid, exit_code, started_at) "
                    "VALUES(?,?,?,'running',?,NULL,?)", (run_id, name, command, proc.pid, time.time()))
    asyncio.create_task(_pump(run_id, name, proc, ws))
    await _changed(run_id, name)
    return get(run_id, name)


async def stop(run_id, name, status="stopped"):
    row = get(run_id, name)
    if not row:
        raise ValueError(f"no service named {name}")
    db.conn.execute("UPDATE services SET status=? WHERE run_id=? AND name=?", (status, run_id, name))
    proc = procs.pop((run_id, name), None)
    if proc and proc.returncode is None:
        kill_tree(proc.pid)
        try:
            await asyncio.wait_for(proc.wait(), 10)
        except asyncio.TimeoutError:
            pass
    await _changed(run_id, name)
    return get(run_id, name)


async def restart(run_id, ws, name):
    row = get(run_id, name)
    if not row:
        raise ValueError(f"no service named {name}")
    await stop(run_id, name)
    return await start(run_id, ws, name, row["command"])


async def stop_all(run_id, forget=False):
    """Run Stop / Delete: stop every service (the caller kills the run's job for anything else)."""
    for row in listing(run_id):
        if row["status"] == "running":
            await stop(run_id, row["name"])
    if forget:
        db.conn.execute("DELETE FROM services WHERE run_id=?", (run_id,))


async def restart_all():
    """Server startup: the old processes died with the old server (KILL_ON_JOB_CLOSE); start them again."""
    for row in db.all_("SELECT services.*, runs.workspace FROM services JOIN runs ON runs.id=services.run_id "
                       "WHERE services.status='running'"):
        try:
            await start(row["run_id"], row["workspace"], row["name"], row["command"])
            print(f"[sgc] restarted service {row['name']} (run {row['run_id']})", flush=True)
        except Exception as e:
            db.conn.execute("UPDATE services SET status='exited' WHERE run_id=? AND name=?", (row["run_id"], row["name"]))
            print(f"[sgc] couldn't restart service {row['name']}: {e!r}", flush=True)
