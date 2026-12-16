"""Headless start/stop for the server and the cloudflared tunnel. Run with pythonw so nothing shows a window.
  start-hidden.pyw       start both (skips whichever is already up), open the site, message box on failure
  start-hidden.pyw stop   stop both, message box to confirm
  start-hidden.pyw watch  stay running: restart whichever is down (the Startup folder runs this at login)
  (internal) start-hidden.pyw wrap LOG cmd...   run cmd with no window, its output into LOG, rotated past 5 MB
Each process is found by its port: the server's 8787 and the tunnel's metrics port 20241.
ponytail: assumes nothing else on this machine listens on 20241 (cloudflared's default metrics port)."""
import contextlib
import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(ROOT, "data", "logs")
METRICS = 20241
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: a hidden console, which agent subprocesses inherit instead of popping their own
MAX_LOG = 5 * 1024 * 1024
STOPPED = os.path.join(ROOT, "data", "stopped")  # written by stop so the watcher stands down; start/login clear it
WATCH_EVERY = 20  # seconds between checks
SERVER_GRACE = 3  # checks unanswered (~1 min) before a hung/dead server is restarted
TUNNEL_GRACE = 15  # checks (~5 min) a live tunnel may stay unconnected before it's restarted


def env_file():
    env = {}
    with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
        for line in f:
            k, _, v = line.strip().partition("=")
            env[k.strip()] = v.strip().strip("'\"")
    return env


def answers(url):
    """True if anything answers HTTP at url (an error status still means the process is up)."""
    try:
        urllib.request.urlopen(url, timeout=2)
    except urllib.error.HTTPError:
        pass
    except OSError:
        return False
    return True


def tunnel_ready():
    try:
        return urllib.request.urlopen(f"http://127.0.0.1:{METRICS}/ready", timeout=2).status == 200
    except OSError:
        return False


def box(text, error=False):
    ctypes.windll.user32.MessageBoxW(0, text, "Supergroupchat", (0x10 if error else 0x40) | 0x40000)  # icon | topmost


def spawn(log, cmd, env=None):
    os.makedirs(LOGS, exist_ok=True)
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return subprocess.Popen([pyw, os.path.abspath(__file__), "wrap", os.path.join(LOGS, log), *cmd],
                            cwd=ROOT, env=env, creationflags=NO_WINDOW)


def wrap(log, cmd):
    """Stay alive as the child's parent and copy its output into log, rotating to log.1 past MAX_LOG."""
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    f = open(log, "ab")
    for line in p.stdout:
        if f.tell() > MAX_LOG:
            f.close()
            try:
                os.replace(log, log + ".1")
            except OSError:
                pass  # something holds the old file open; keep appending (a dead wrapper would break the child's stdout)
            f = open(log, "ab")
        f.write(line)
        f.flush()
    f.close()
    sys.exit(p.wait())


def launch(name, env):
    """Spawn the server or the tunnel (detached, logged). None if it can't be."""
    if name == "server":
        py = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
        py = py if os.path.exists(py) else os.path.join(os.path.dirname(sys.executable), "python.exe")
        return spawn("server.log", [py, "-m", "backend.main"], {**os.environ, "PYTHONUNBUFFERED": "1"})
    cf = shutil.which("cloudflared") or os.path.expandvars(r"%ProgramFiles(x86)%\cloudflared\cloudflared.exe")
    token = env.get("TUNNEL_TOKEN")
    if not token:
        return None
    # cloudflared reads TUNNEL_TOKEN from its env, which keeps the token out of process listings
    return spawn("tunnel.log", [cf, "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{METRICS}", "run"],
                 {**os.environ, "TUNNEL_TOKEN": token})


def start():
    with contextlib.suppress(FileNotFoundError):
        os.remove(STOPPED)
    env = env_file()
    if not env.get("TUNNEL_TOKEN"):
        return box("Tunnel not started: TUNNEL_TOKEN is missing from .env", error=True)
    local = f"http://127.0.0.1:{int(env.get('PORT') or 8787)}"
    procs = {}
    if not answers(local):
        procs["server"] = launch("server", env)
    if not answers(f"http://127.0.0.1:{METRICS}/ready"):
        procs["tunnel"] = launch("tunnel", env)
    up = {"server": lambda: answers(local), "tunnel": tunnel_ready}
    pending = set(up)
    deadline = time.time() + 30
    while pending and time.time() < deadline:
        for name in list(pending):
            if up[name]():
                pending.discard(name)
            elif name in procs and procs[name].poll() is not None:
                deadline = 0  # it exited; no point waiting out the 30 s
        time.sleep(0.5)
    # the watcher keeps both up from here on (a second copy just exits)
    subprocess.Popen([os.path.join(os.path.dirname(sys.executable), "pythonw.exe"), os.path.abspath(__file__), "watch"],
                     cwd=ROOT, creationflags=NO_WINDOW)
    if pending:
        logs = {"server": "server.log", "tunnel": "tunnel.log"}
        box("\n".join(f"The {n} failed to start (the watcher keeps retrying).\nLog: {os.path.join(LOGS, logs[n])}\n"
                      for n in sorted(pending)), error=True)
    else:
        webbrowser.open(env.get("PUBLIC_URL") or "https://groupchat.solutionhaven.net")


def note(msg):
    os.makedirs(LOGS, exist_ok=True)
    with open(os.path.join(LOGS, "watch.log"), "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def kill_port(port):
    # /T: the server's agent turns and services go with it (and its job objects kill any orphans on close)
    for pid in listeners(port):
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, creationflags=NO_WINDOW)


def watch():
    """Forever: restart the server if it stops answering, the tunnel if it dies or can't connect for minutes.
    Covers what took the site down before: cloudflared exiting when DNS wasn't up yet, and nothing running after a
    reboot. ponytail: polls; can't help while the laptop sleeps (the site is down then whatever runs)."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    mutex = k32.CreateMutexW(None, False, r"Local\sgc-watch")  # noqa: F841 held until this process exits
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: a watcher is already running
        return
    with contextlib.suppress(FileNotFoundError):
        os.remove(STOPPED)  # a fresh login (or start) brings it back even if it was stopped before
    note("watcher started")
    down = {"server": 0, "tunnel": 0}
    while True:
        try:
            if os.path.exists(STOPPED):
                down = dict.fromkeys(down, 0)
            else:
                env = env_file()
                port = int(env.get("PORT") or 8787)
                down["server"] = 0 if answers(f"http://127.0.0.1:{port}") else down["server"] + 1
                down["tunnel"] = 0 if tunnel_ready() else down["tunnel"] + 1
                if down["server"] >= SERVER_GRACE:
                    note("server not answering; restarting it")
                    kill_port(port)
                    launch("server", env)
                    down["server"] = 0
                tunnel_alive = answers(f"http://127.0.0.1:{METRICS}/ready")
                if down["tunnel"] and (not tunnel_alive or down["tunnel"] >= TUNNEL_GRACE):
                    note("tunnel " + ("not running" if not tunnel_alive else "not connected for 5 min") + "; restarting it")
                    kill_port(METRICS)
                    if not launch("tunnel", env):
                        note("TUNNEL_TOKEN missing from .env")
                    down["tunnel"] = 0
        except Exception as e:  # never let one bad check (e.g. .env mid-edit) end the watcher
            note(f"check failed: {e!r}")
        time.sleep(WATCH_EVERY)


def listeners(port):
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, creationflags=NO_WINDOW).stdout
    return {int(m) for m in re.findall(rf"127\.0\.0\.1:{port}\s+\S+\s+LISTENING\s+(\d+)", out)}


def stop():
    os.makedirs(os.path.dirname(STOPPED), exist_ok=True)
    open(STOPPED, "w").close()  # first, so the watcher doesn't restart what we're stopping
    port = int(env_file().get("PORT") or 8787)
    stopped = []
    for name, p in (("server", port), ("tunnel", METRICS)):
        if listeners(p):
            kill_port(p)
            stopped.append(name)
    box(f"Stopped the {' and '.join(stopped)}." if stopped else "Nothing was running.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["wrap"]:
        wrap(sys.argv[2], sys.argv[3:])
    elif sys.argv[1:2] == ["watch"]:
        watch()
    elif sys.argv[1:2] == ["stop"]:
        stop()
    else:
        try:
            start()
        except Exception as e:  # pythonw has no console; without this a missing .env fails with no sign at all
            box(f"Couldn't start: {e!r}", error=True)
