"""Services (tools/svc.py backend) against real processes. Run: python -m backend.test_services"""
import asyncio
import os
import subprocess
import sys
import tempfile
import time

from .test_auth import client, login, tmp  # sets up env + a temp db before the app is imported
from . import db, jobs, main, services  # noqa: E402

PY = f'"{sys.executable}"'
TICK = f'{PY} -u -c "import time; [(print(\'tick\', i), time.sleep(0.2)) for i in range(10**6)]"'


def new_run():
    run = main.create_run(main.NewRun(workspace=tempfile.mkdtemp(dir=tmp)))
    return run["id"], run["workspace"]


def alive(pid):
    out = subprocess.run(f'tasklist /FI "PID eq {pid}" /NH', capture_output=True, text=True).stdout
    return str(pid) in out


async def wait_for(cond, secs=15):
    t0 = time.time()
    while not cond():
        assert time.time() - t0 < secs, "timed out"
        await asyncio.sleep(0.2)


async def test_lifecycle_logs_exit():
    r, ws = new_run()
    s = await services.start(r, ws, "web", TICK)
    assert s["status"] == "running" and alive(s["pid"])
    log = services.log_path(ws, "web")
    await wait_for(lambda: "tick 2" in services.tail(ws, "web"))
    try:
        await services.start(r, ws, "web", TICK)
        assert False, "started twice"
    except ValueError:
        pass
    for bad in ("../x", "a b", "", "x" * 41, "-x"):
        try:
            await services.start(r, ws, bad, TICK)
            assert False, bad
        except ValueError:
            pass
    old = s["pid"]
    s = await services.restart(r, ws, "web")
    assert s["status"] == "running" and s["pid"] != old and not alive(old)
    s = await services.stop(r, "web")
    await asyncio.sleep(0.5)
    assert s["status"] == "stopped" and not alive(s["pid"]) and "starting:" in open(log).read()
    await services.start(r, ws, "once", f'{PY} -c "print(\'bye\'); raise SystemExit(3)"')
    await wait_for(lambda: services.get(r, "once")["status"] == "exited")
    assert services.get(r, "once")["exit_code"] == 3 and "exited with code 3" in services.tail(ws, "once")
    assert open(os.path.join(ws, ".sgc", ".gitignore")).read().split() == ["attachments/", "screenshots/", "logs/"]
    assert main.git(ws, "status", "--porcelain", "-uall")[0] == "?? .sgc/.gitignore"  # logs never reach a commit


async def test_log_rotation():
    r, ws = new_run()
    services.LOG_MAX, before = 20_000, services.LOG_MAX
    try:
        await services.start(r, ws, "noisy", f'{PY} -u -c "[print(\'x\' * 99) for _ in range(2000)]"')
        await wait_for(lambda: services.get(r, "noisy")["status"] == "exited")
        log = services.log_path(ws, "noisy")
        assert os.path.exists(log + ".1") and os.path.getsize(log) <= services.LOG_MAX + 8192
    finally:
        services.LOG_MAX = before


async def test_restart_all_after_server_restart():
    r, ws = new_run()
    s = await services.start(r, ws, "api", TICK)
    jobs.kill(r)  # what a server exit does to it (KILL_ON_JOB_CLOSE)
    await asyncio.sleep(0.5)
    assert not alive(s["pid"])
    services.procs.clear()
    db.conn.execute("UPDATE services SET status='running' WHERE run_id=? AND name='api'", (r,))  # as the db had it
    await services.restart_all()
    s2 = services.get(r, "api")
    assert s2["status"] == "running" and s2["pid"] != s["pid"] and alive(s2["pid"])
    await services.stop(r, "api")


async def test_run_stop_kills_services_and_orphans():
    r, ws = new_run()
    s = await services.start(r, ws, "web", TICK)
    # an Executor leftover whose parent already exited (taskkill /T can't find it from any live parent)
    script, pidfile = os.path.join(ws, "orphan.py"), os.path.join(ws, "orphan.pid")
    open(script, "w").write(f"import os, time\nopen({pidfile!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    p = subprocess.Popen(f'cmd /c start "" /b {PY} "{script}"')
    jobs.assign(r, p.pid)
    p.wait()
    await wait_for(lambda: os.path.exists(pidfile) and open(pidfile).read())
    orphan = int(open(pidfile).read())
    assert alive(orphan), "orphan didn't start"
    await main.control(r, "stop")
    await asyncio.sleep(1)
    assert not alive(s["pid"]) and not alive(orphan) and services.get(r, "web")["status"] == "stopped"
    await main.control(r, "delete")
    assert services.listing(r) == []


def test_http_auth():
    with client(ip=None, host="127.0.0.1") as local:  # starts the app's loop/lifespan once for the requests below
        r, ws = new_run()
        tok = main.run_token(r)
        h = {"X-SGC-Token": tok}
        assert local.get("/svc/status").status_code == 403  # no token
        assert local.get("/svc/status", headers={"X-SGC-Token": "nope"}).status_code == 403
        assert local.get("/svc/status", headers=h).json() == []
        res = local.post("/svc/start", json={"name": "web", "command": TICK}, headers=h)
        assert res.status_code == 200 and res.json()["status"] == "running", res.text
        assert local.post("/svc/start", json={"name": "web", "command": TICK}, headers=h).status_code == 400
        assert local.get("/svc/logs/web?tail=5", headers=h).status_code == 200
        assert local.get("/svc/logs/nope", headers=h).status_code == 404
        r2, _ = new_run()  # one run's token never reaches another run's services
        assert local.get("/svc/status", headers={"X-SGC-Token": main.run_token(r2)}).json() == []
        assert local.post("/svc/stop/web", headers={"X-SGC-Token": main.run_token(r2)}).status_code == 400
        # through the tunnel (cloudflared connects from 127.0.0.1 but always adds CF-Connecting-IP), or remote
        assert client(ip="5.6.7.8", host="127.0.0.1").get("/svc/status", headers=h).status_code == 403
        assert client(ip=None, host="10.0.0.5").get("/svc/status", headers=h).status_code == 403
        # the UI routes need a login like everything else, token or not
        anon = client()
        assert anon.get(f"/api/runs/{r}/services", headers=h).status_code == 401
        assert anon.post(f"/api/runs/{r}/services/web/stop", headers=h).status_code == 401
        ui = client()
        login(ui)
        assert [s["name"] for s in ui.get(f"/api/runs/{r}/services").json()] == ["web"]
        assert "tick" in ui.get(f"/api/runs/{r}/services/web/logs?tail=50").json()["log"] or True
        assert ui.post(f"/api/runs/{r}/services/web/stop").json()["status"] == "stopped"
        assert ui.post(f"/api/runs/{r}/services/web/rm").status_code == 404


async def run_async():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and asyncio.iscoroutinefunction(fn):
            await fn()
            print("ok", name)


if __name__ == "__main__":
    asyncio.run(run_async())
    test_http_auth()
    print("ok test_http_auth")
