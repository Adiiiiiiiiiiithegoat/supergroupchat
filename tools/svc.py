"""Long-running services for this run (dev servers, watchers, databases), kept by the supergroupchat backend.

    python tools/svc.py start <name> -- <command ...>
    python tools/svc.py stop <name>
    python tools/svc.py restart <name>
    python tools/svc.py status
    python tools/svc.py logs <name> [--tail N]

Services run with the workspace as cwd, survive the end of your turn and server restarts, and log to
.sgc/logs/<name>.log. The backend sets SGC_SVC_URL and SGC_RUN_TOKEN for Executor turns; run this as a plain single
command (an env-var prefix, `cd ... &&` or `;` chain would not match the Executor's allowlist and gets blocked).
For a command with && or pipes, pass it as one quoted argument: start web -- "npm install && npm run dev".
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request


def call(method, path, body=None):
    url, token = os.getenv("SGC_SVC_URL"), os.getenv("SGC_RUN_TOKEN")
    if not url or not token:
        sys.exit("SGC_SVC_URL / SGC_RUN_TOKEN aren't set: run this from an Executor turn")
    req = urllib.request.Request(url + path, method=method, headers={"X-SGC-Token": token, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"error {e.code}: {json.loads(e.read() or b'{}').get('detail', e.reason)}")
    except urllib.error.URLError as e:
        sys.exit(f"can't reach the supergroupchat backend at {url}: {e.reason}")


def show(s):
    code = f", exit code {s['exit_code']}" if s.get("exit_code") is not None else ""
    print(f"{s['name']}: {s['status']}{code} (pid {s.get('pid')})  {s['command']}")


def main(argv):
    cmd, rest = (argv[0], argv[1:]) if argv else ("help", [])
    if cmd == "start" and len(rest) >= 3 and rest[1] == "--":
        args = rest[2:]
        show(call("POST", "/start", {"name": rest[0], "command": args[0] if len(args) == 1 else subprocess.list2cmdline(args)}))
        print(f"log: .sgc/logs/{rest[0]}.log")
    elif cmd in ("stop", "restart") and len(rest) == 1:
        show(call("POST", f"/{cmd}/{rest[0]}"))
    elif cmd == "status" and not rest:
        rows = call("GET", "/status")
        for s in rows:
            show(s)
        if not rows:
            print("no services")
    elif cmd == "logs" and rest and (len(rest) == 1 or (len(rest) == 3 and rest[1] == "--tail" and rest[2].isdigit())):
        print(call("GET", f"/logs/{rest[0]}?tail={rest[2] if len(rest) == 3 else 100}")["log"])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
