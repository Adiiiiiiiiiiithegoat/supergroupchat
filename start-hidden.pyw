"""Headless start/stop for the server and the cloudflared tunnel. Run with pythonw so nothing shows a window.
  start-hidden.pyw       start both (skips whichever is already up), open the site, message box on failure
  start-hidden.pyw stop   stop both, message box to confirm
  (internal) start-hidden.pyw wrap LOG cmd...   run cmd with no window, its output into LOG, rotated past 5 MB
Each process is found by its port: the server's 8787 and the tunnel's metrics port 20241.
ponytail: assumes nothing else on this machine listens on 20241 (cloudflared's default metrics port)."""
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
SITE = "https://groupchat.solutionhaven.net"
METRICS = 20241
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: a hidden console, which agent subprocesses inherit instead of popping their own
MAX_LOG = 5 * 1024 * 1024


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


def start():
    env = env_file()
    port = int(env.get("PORT") or 8787)
    local = f"http://127.0.0.1:{port}"
    procs = {}
    if not answers(local):
        py = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
        py = py if os.path.exists(py) else os.path.join(os.path.dirname(sys.executable), "python.exe")
        procs["server"] = spawn("server.log", [py, "-m", "backend.main"], {**os.environ, "PYTHONUNBUFFERED": "1"})
    if not answers(f"http://127.0.0.1:{METRICS}/ready"):
        cf = shutil.which("cloudflared") or os.path.expandvars(r"%ProgramFiles(x86)%\cloudflared\cloudflared.exe")
        token = env.get("TUNNEL_TOKEN")
        if not token:
            return box("Tunnel not started: TUNNEL_TOKEN is missing from .env", error=True)
        procs["tunnel"] = spawn("tunnel.log", [cf, "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{METRICS}",
                                               "run", "--token", token])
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
    if pending:
        logs = {"server": "server.log", "tunnel": "tunnel.log"}
        box("\n".join(f"The {n} failed to start.\nLog: {os.path.join(LOGS, logs[n])}\n"
                      for n in sorted(pending)), error=True)
    else:
        webbrowser.open(SITE)


def listeners(port):
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, creationflags=NO_WINDOW).stdout
    return {int(m) for m in re.findall(rf"127\.0\.0\.1:{port}\s+\S+\s+LISTENING\s+(\d+)", out)}


def stop():
    port = int(env_file().get("PORT") or 8787)
    stopped = []
    for name, p in (("server", port), ("tunnel", METRICS)):
        pids = listeners(p)
        for pid in pids:
            # /T: the server's agent turns and services go with it (and its job objects kill any orphans on close)
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, creationflags=NO_WINDOW)
        if pids:
            stopped.append(name)
    box(f"Stopped the {' and '.join(stopped)}." if stopped else "Nothing was running.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["wrap"]:
        wrap(sys.argv[2], sys.argv[3:])
    elif sys.argv[1:2] == ["stop"]:
        stop()
    else:
        try:
            start()
        except Exception as e:  # pythonw has no console; without this a missing .env fails with no sign at all
            box(f"Couldn't start: {e!r}", error=True)
