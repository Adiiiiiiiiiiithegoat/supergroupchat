"""Loop-driver checks against a scripted fake `claude`. Run: python -m backend.test_loop"""
import asyncio
import json
import os
import tempfile
import time

tmp = tempfile.mkdtemp()
os.environ["SGC_DB"] = os.path.join(tmp, "test.db")
from . import db, main  # noqa: E402  (must import after SGC_DB is set)

script, prompts, models, mcps, resumes, perms, bypasses = [], [], [], [], [], [], []


async def fake_turn(role, prompt, cwd, **kw):
    assert script, f"unexpected {role} turn (driver retried?)"
    want, res = script.pop(0)
    assert role == want, (role, want)
    prompts.append(prompt)
    models.append((role, kw.get("model")))
    mcps.append((role, kw.get("mcp")))
    resumes.append((role, kw.get("resume")))
    bypasses.append((role, kw.get("bypass")))
    if "ask" in res:  # the Executor hits a tool call outside its allowlist
        res = {**res}
        perms.append(await kw["on_permission"](res.pop("ask")))
    if res.get("session_id") and kw.get("on_session"):
        await kw["on_session"](res["session_id"])
    if "side_effect" in res:
        res = {**res}
        res.pop("side_effect")(cwd, kw)
    return {"session_id": None, "tools": [], "is_error": False, "limited": None, "model_error": False, "model": None, **res}


main.run_turn = fake_turn
main.RETRY_WAIT = 0
real_ensure = main.style.ensure


async def fake_ensure(slug):  # the real one may fetch a page and run a turn
    return None if slug == "opus-4-1" else f"- NOTES FOR {slug}"


main.style.ensure = fake_ensure


def new_run():
    ws = os.path.join(tmp, f"ws{len(db.all_('SELECT id FROM runs'))}")
    run_id = main.create_run(main.NewRun(workspace=ws))["id"]
    return run_id, db.main_thread(run_id)["id"]


def roles(run_id):
    return [m["role"] for m in db.all_("SELECT role FROM messages WHERE run_id=? ORDER BY id", run_id)]


async def drive_with(run_id, *turns, loop=True):
    script[:] = turns
    prompts.clear()
    main.want_loop[run_id] = loop
    if loop:
        await main.set_run(run_id, status="running")
    await main.drive(run_id)
    assert not script, f"turns never ran: {script}"


async def test_planner_error_keeps_executor_report_pending():
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", {"text": "did it"}), ("planner", {"text": "boom", "is_error": True}))
    assert db.get_run(r)["status"] == "paused"
    assert roles(r)[-1] == "system"
    assert [m["role"] for m in main.pending_for_planner(r, t)] == ["executor"]
    await drive_with(r, ("planner", {"text": "looks good\nSTATUS: DONE"}))  # Resume
    assert "Executor report (round 1)" in prompts[0] and "did it" in prompts[0]
    assert db.get_run(r)["status"] == "done"


async def test_planner_error_while_chatting_doesnt_retry():
    r, t = new_run()
    await main.post(r, t, "aditya", "hi")
    await drive_with(r, ("planner", {"text": "boom", "is_error": True}), loop=False)
    assert db.get_run(r)["status"] == "discussing"
    assert [m["role"] for m in main.pending_for_planner(r, t)] == ["aditya"]


async def test_planning_note_only_before_start():
    r, t = new_run()
    await main.post(r, t, "aditya", "let's plan")
    await drive_with(r, ("planner", {"text": "questions\nSTATUS: NEED_ADITYA"}), loop=False)
    assert prompts[0].startswith("[Planning phase")
    await main.control(r, "start")
    script[:] = [("planner", {"text": "first step\nSTATUS: NEED_ADITYA"})]
    prompts.clear()
    await main.drivers[r]
    assert "Planning phase" not in prompts[0] and "Aditya pressed Start" in prompts[0]


LIMITED = {"text":"You've hit your limit", "is_error": True, "limited": {"resets_at": None}}  # reset time unknown


def commits(run_id):
    return main.git(db.get_run(run_id)["workspace"], "rev-list", "--count", "HEAD")[0]


async def test_executor_usage_limit_not_counted_or_committed():
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    before = commits(r)
    await drive_with(r, ("executor", LIMITED))
    run = db.get_run(r)
    assert (run["status"], run["round"], commits(r)) == ("paused", 0, before)
    assert run["auto_resume_at"] is None and r not in main.auto_resumes  # unknown reset: wait for Aditya
    assert roles(r)[-1] == "system" and "usage limit" in db.all_("SELECT content FROM messages WHERE run_id=?", r)[-1]["content"]
    assert "executor" not in roles(r)
    await drive_with(r, ("executor", {"text": "did it"}), ("planner", {"text": "ok\nSTATUS: DONE"}))  # Resume
    assert prompts[0].split("\n\n[Round 1.")[0] == "do it"  # same instruction rerun
    assert db.get_run(r)["round"] == 1 and commits(r) == str(int(before) + 1)


async def test_planner_usage_limit_pauses_and_keeps_pending():
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", {"text": "did it"}), ("planner", LIMITED))
    assert db.get_run(r)["status"] == "paused"
    assert [m["role"] for m in main.pending_for_planner(r, t)] == ["executor"]


async def test_new_workspace_gets_gitignore_in_initial_commit():
    r, _ = new_run()
    ws = db.get_run(r)["workspace"]
    assert main.git(ws, "ls-files")[0] == ".gitignore"
    assert "__pycache__/" in open(os.path.join(ws, ".gitignore")).read()
    keep = os.path.join(tmp, "has_gitignore")
    os.makedirs(keep)
    open(os.path.join(keep, ".gitignore"), "w").write("mine\n")
    main.create_run(main.NewRun(workspace=keep))
    assert open(os.path.join(keep, ".gitignore")).read() == "mine\n"


async def test_startup_pauses_running_runs():
    a, _ = new_run()
    b, _ = new_run()
    db.update_run(a, status="running")
    db.update_run(b, status="done")
    main.reset_stale_runs()
    assert (db.get_run(a)["status"], db.get_run(b)["status"]) == ("paused", "done")


main.AUTO_RESUME_GRACE = 0
OK, DONE = ("executor", {"text": "did it"}), ("planner", {"text": "ok\nSTATUS: DONE"})


def limited_for(seconds):
    return {"text": "You've hit your limit", "is_error": True, "limited": {"resets_at": time.time() + seconds}}


async def limited_run(seconds=0.3):
    """A running loop whose executor hits a usage limit with a known reset time."""
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", limited_for(seconds)))
    run = db.get_run(r)
    assert run["status"] == "paused" and run["auto_resume_at"] and r in main.auto_resumes
    return r


async def settle(r):
    if r in main.drivers:
        await main.drivers[r]


async def test_auto_resume_fires_after_reset():
    r = await limited_run()
    script[:] = [OK, DONE]
    await main.auto_resumes[r]
    await settle(r)
    run = db.get_run(r)
    assert (run["status"], run["round"], run["auto_resume_at"]) == ("done", 1, None)
    assert not script


async def test_auto_resume_cancelled_by_button_stop_message_or_manual_resume():
    triggers = {
        "cancel_auto": ([], lambda r: main.control(r, "cancel_auto"), "paused"),
        "stop": ([], lambda r: main.control(r, "stop"), "stopped"),
        "message": ([("planner", {"text": "noted\nSTATUS: NEED_ADITYA"})],
                    lambda r: main.message(r, main.Msg(text="hold on")), "paused"),
        "resume": ([OK, DONE], lambda r: main.control(r, "resume"), "done"),
    }
    for name, (turns, trigger, final) in triggers.items():
        r = await limited_run(0.5)
        task = main.auto_resumes[r]
        script[:] = turns
        await trigger(r)
        await settle(r)
        await asyncio.sleep(0.8)  # well past the reset: a surviving auto-resume would have fired by now
        await settle(r)
        run = db.get_run(r)
        assert task.cancelled() and r not in main.auto_resumes, name
        assert (run["status"], run["auto_resume_at"]) == (final, None), (name, run["status"])
        assert not script, name


async def test_restart_reschedules_auto_resume():
    r = await limited_run()
    main.auto_resumes.pop(r).cancel()  # the server died: in-memory task gone, time still on the run
    assert db.get_run(r)["auto_resume_at"]
    script[:] = [OK, DONE]
    main.reschedule_auto_resumes()
    await main.auto_resumes[r]
    await settle(r)
    assert db.get_run(r)["status"] == "done"


async def test_archive_and_delete_run_keep_workspace():
    r, t = new_run()
    await main.post(r, t, "aditya", "hi")
    ws = db.get_run(r)["workspace"]
    await main.control(r, "archive")
    assert db.get_run(r)["archived"] == 1
    listed = next(x for x in main.list_runs() if x["id"] == r)
    assert listed["last_activity"] == db.all_("SELECT created_at FROM messages WHERE run_id=?", r)[-1]["created_at"]
    await main.control(r, "unarchive")
    assert db.get_run(r)["archived"] == 0
    db.update_run(r, status="running")
    try:
        await main.control(r, "delete")
        assert False, "deleted a running run"
    except main.HTTPException as e:
        assert e.status_code == 409
    db.update_run(r, status="stopped")
    await main.control(r, "delete")
    assert db.get_run(r) is None
    assert not db.all_("SELECT id FROM threads WHERE run_id=?", r) + db.all_("SELECT id FROM messages WHERE run_id=?", r)
    assert main.git(ws, "rev-list", "--count", "HEAD")[0] == "1"  # workspace and its history untouched


async def test_new_screenshots_attached_and_sent_to_planner():
    r, t = new_run()
    ws = db.get_run(r)["workspace"]
    old = os.path.join(ws, ".sgc", "screenshots", "round-0-old-390.png")
    os.makedirs(os.path.dirname(old))
    open(old, "wb").write(b"x")
    os.utime(old, (0, 0))  # from an earlier round: not attached again

    def shoot(cwd, kw):
        assert kw["env"] == {"SGC_ROUND": "1", "SGC_RUN_TOKEN": main.run_token(r), "SGC_SVC_URL": f"http://127.0.0.1:{main.PORT}/svc"}
        for f in ("round-1-home-1440.png", "round-1-home-390.png", "notes.txt"):
            open(os.path.join(cwd, ".sgc", "screenshots", f), "wb").write(b"x")
    await main.post(r, t, "planner", "build it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", {"text": "built", "side_effect": shoot}), ("planner", {"text": "ok\nSTATUS: DONE"}))
    assert "screenshot.py" in prompts[0] and "round-1-<name>-1440.png" in prompts[0]
    ex = db.one("SELECT * FROM messages WHERE run_id=? AND role='executor'", r)
    assert [a["file"] for a in ex["meta"]["attachments"]] == ["round-1-home-1440.png", "round-1-home-390.png"]
    assert os.path.join(ws, ".sgc", "screenshots", "round-1-home-390.png") in prompts[1]
    assert "round-0-old" not in prompts[1] and "notes.txt" not in prompts[1]
    assert "screenshots/" not in main.git(ws, "show", "--name-only", "--format=", "HEAD")[0]  # never committed


async def test_models_per_role_and_model_error_pauses():
    r, t = new_run()
    try:
        await main.set_models(r, main.Models(planner_model="opus & calc", executor_model=None))
        assert False, "accepted a model name cmd.exe would split"
    except main.HTTPException as e:
        assert e.status_code == 400
    await main.set_models(r, main.Models(planner_model="opus", executor_model="claude-haiku-5-5"))
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    models.clear()
    bad = {"text": "There's an issue with the selected model (opus).", "is_error": True, "model_error": True}
    await drive_with(r, ("executor", {"text": "did it", "model": "claude-haiku-5-5"}), ("planner", bad))
    assert models == [("executor", "claude-haiku-5-5"), ("planner", "opus")]
    run = db.get_run(r)
    assert run["status"] == "paused" and run["auto_resume_at"] is None and r not in main.auto_resumes  # no retry
    last = db.all_("SELECT * FROM messages WHERE run_id=? ORDER BY id", r)[-1]
    assert last["role"] == "system" and last["meta"] == {"model_error": True} and "rejected the Planner model (opus)" in last["content"]
    assert db.one("SELECT * FROM messages WHERE run_id=? AND role='executor'", r)["meta"]["model"] == "claude-haiku-5-5"
    await main.set_models(r, main.Models(planner_model="", executor_model="claude-haiku-5-5"))  # back to default
    models.clear()
    await drive_with(r, ("planner", {"text": "ok\nSTATUS: DONE", "model": "claude-opus-5-5"}))  # Resume retries the review
    assert models == [("planner", None)] and "Executor report (round 1)" in prompts[0]
    assert db.one("SELECT * FROM messages WHERE run_id=? AND role='planner' ORDER BY id DESC", r)["meta"]["model"] == "claude-opus-5-5"
    # a rejected executor model: round not counted or committed, paused
    await main.post(r, t, "planner", "more\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", {**bad, "text": "You're out of usage credits. Switch to another model"}))
    assert (db.get_run(r)["round"], db.get_run(r)["status"]) == (1, "paused") and "executor" != roles(r)[-1]



async def test_mcp_none_by_default_and_per_run_servers():
    r, t = new_run()
    ws = db.get_run(r)["workspace"]
    with open(os.path.join(ws, ".mcp.json"), "w", encoding="utf-8") as f:
        json.dump({"mcpServers": {"demo": {"command": "python", "args": ["demo.py"]}}}, f)
    assert "demo" in main.get_mcp(r)["available"] and main.get_mcp(r)["enabled"] == []
    try:
        await main.set_mcp(r, main.Mcp(servers=["nope"]))
        assert False, "enabled a server that isn't configured"
    except main.HTTPException as e:
        assert e.status_code == 400
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    mcps.clear()
    await drive_with(r, ("executor", {"text": "did it"}), ("planner", {"text": "ask\nSTATUS: NEED_ADITYA"}))
    assert mcps == [("executor", []), ("planner", [])]
    await main.set_mcp(r, main.Mcp(servers=["demo"]))
    assert main.get_mcp(r)["enabled"] == ["demo"]
    await main.post(r, t, "planner", "again\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    mcps.clear()
    await drive_with(r, ("executor", {"text": "did it"}), ("planner", {"text": "ok\nSTATUS: DONE"}))
    assert mcps == [("executor", ["demo"]), ("planner", ["demo"])]  # run_turn itself keeps the Planner MCP-free


async def test_executor_resumes_warm_session_starts_fresh_when_cold():
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    resumes.clear()
    await drive_with(r, ("executor", {"text": "did it", "session_id": "exec-1"}), ("planner", {"text": "more\nSTATUS: CONTINUE"}),
                     ("executor", {"text": "did more", "session_id": "exec-1"}), ("planner", {"text": "ask\nSTATUS: NEED_ADITYA"}))
    assert [x for x in resumes if x[0] == "executor"] == [("executor", None), ("executor", "exec-1")]  # warm: same session
    db.conn.execute("UPDATE messages SET created_at=? WHERE run_id=? AND role='executor'", ("2020-01-01T00:00:00+00:00", r))
    main.touched["exec-1"] = time.time() - 2 * 3600  # last turn or keep-alive two hours ago
    await main.post(r, t, "planner", "again\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    resumes.clear()
    await drive_with(r, ("executor", {"text": "ok", "session_id": "exec-2"}), ("planner", {"text": "fine\nSTATUS: DONE"}))
    assert resumes[0] == ("executor", None)  # an hour+ later the cache is cold: fresh session, not a full re-write


async def test_permission_waits_for_aditya():
    r, t = new_run()
    await main.post(r, t, "planner", "deploy\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    ask = {"tool_name": "Bash", "tool_use_id": "tu-1", "input": {"command": "vercel deploy --prod"}, "description": "Deploy"}

    async def aditya():
        while "tu-1" not in main.perm_waits:
            await asyncio.sleep(0.01)
        assert main.speaking[t]["perm"]["summary"] == "Bash: vercel deploy --prod"  # a reloaded page sees the prompt too
        try:
            await main.answer_permission(r, main.Permission(id="tu-1", decision="maybe"))
            assert False, "accepted an unknown decision"
        except main.HTTPException as e:
            assert e.status_code == 400
        await main.answer_permission(r, main.Permission(id="tu-1", decision="always"))

    perms.clear()
    helper = asyncio.create_task(aditya())
    await drive_with(r, ("executor", {"text": "deployed", "ask": ask}), ("planner", {"text": "ok\nSTATUS: DONE"}))
    await helper
    assert perms == ["always"] and "tu-1" not in main.perm_waits
    try:
        await main.answer_permission(r, main.Permission(id="tu-1", decision="allow"))
        assert False, "answered a request that's no longer waiting"
    except main.HTTPException as e:
        assert e.status_code == 409


async def test_bypass_on_by_default_and_switchable():
    r, t = new_run()
    assert db.get_run(r)["executor_bypass"] == 1
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    bypasses.clear()
    await drive_with(r, ("executor", {"text": "did it"}), ("planner", {"text": "more\nSTATUS: CONTINUE"}),
                     ("executor", {"text": "x", "side_effect": lambda cwd, kw: None}), ("planner", {"text": "ok\nSTATUS: NEED_ADITYA"}))
    assert bypasses[0] == ("executor", True) and bypasses[1] == ("planner", False)  # the Planner never bypasses
    await main.set_bypass(r, main.Bypass(bypass=False))
    await main.post(r, t, "planner", "again\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    bypasses.clear()
    await drive_with(r, ("executor", {"text": "y"}), ("planner", {"text": "fine\nSTATUS: DONE"}))
    assert bypasses[0] == ("executor", False)


async def test_keep_alive_pings_only_warm_recent_sessions():
    r, t = new_run()
    await main.set_run(r, status="paused", planner_session="p-1", executor_session="e-1")
    await main.post(r, t, "aditya", "brb")
    now = time.time()
    main.touched["p-1"] = now - 52 * 60   # due: warm for a few more minutes
    main.touched["e-1"] = now - 20 * 60   # not due yet
    due = [(run["id"], role) for run, role in main.due_pings(now) if run["id"] == r]
    assert due == [(r, "planner")], due
    main.touched["p-1"] = now - 70 * 60   # already cold: a ping would pay the full re-write, so leave it
    assert not [x for x in main.due_pings(now) if x[0]["id"] == r]
    main.touched["p-1"] = now - 52 * 60
    db.conn.execute("UPDATE messages SET created_at=? WHERE run_id=?", ("2020-01-01T00:00:00+00:00", r))
    assert not [x for x in main.due_pings(now) if x[0]["id"] == r]  # nothing said for > KEEP_WARM_HOURS: let it go
    calls = []

    async def fake_ping_turn(role, prompt, cwd, **kw):
        calls.append((role, kw["resume"], prompt == main.PING_PROMPT, kw["bypass"]))
        return {"text": "ok", "session_id": kw["resume"], "is_error": False, "usage": {"ctx": 1000}}

    main.run_turn = fake_ping_turn
    try:
        await main.ping(db.get_run(r), "executor")
    finally:
        main.run_turn = fake_turn
    assert calls == [("executor", "e-1", True, True)] and time.time() - main.touched["e-1"] < 5


async def test_planner_can_ask_for_a_fresh_executor():
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    resumes.clear()
    await drive_with(r, ("executor", {"text": "did it", "session_id": "exec-9"}),
                     ("planner", {"text": "Now the settings page.\nEXECUTOR: FRESH\nSTATUS: CONTINUE"}),
                     ("executor", {"text": "done", "session_id": "exec-10"}), ("planner", {"text": "ok\nSTATUS: DONE"}))
    assert [x for x in resumes if x[0] == "executor"] == [("executor", None), ("executor", None)]  # warm, but unrelated task
    assert "EXECUTOR: FRESH" not in prompts[2] and prompts[2].startswith("Now the settings page.")
    ex = db.all_("SELECT * FROM messages WHERE run_id=? AND role='executor' ORDER BY id", r)
    assert [m["meta"]["new_session"] for m in ex] == [True, True]


async def test_cold_planner_starts_fresh_from_handoff_notes():
    r, t = new_run()
    big, said = {"ctx": 100_000}, lambda text: main.post(r, t, "aditya", text)  # worth a fresh start, not yet a rollover
    await said("build chess")
    await drive_with(r, ("planner", {"text": "plan\nSTATUS: NEED_ADITYA", "session_id": "pl-1", "usage": big}), loop=False)
    seen = []

    async def ping_turn(role, prompt, cwd, **kw):
        seen.append(prompt)
        return {"text": "NOTES: chess, dark green board", "session_id": kw["resume"], "is_error": False}

    main.run_turn = ping_turn
    try:
        await main.ping(db.get_run(r), "planner")  # first keep-alive after new chat: handoff notes
        await main.ping(db.get_run(r), "planner")  # nothing new since: a plain ping
    finally:
        main.run_turn = fake_turn
    assert seen == [main.HANDOFF_PROMPT, main.PING_PROMPT] and "dark green" in db.get_run(r)["planner_handoff"]
    await said("add a clock")
    resumes.clear()
    await drive_with(r, ("planner", {"text": "clock it is\nSTATUS: NEED_ADITYA", "session_id": "pl-1", "usage": big}), loop=False)
    assert resumes == [("planner", "pl-1")] and "NOTES" not in prompts[0]  # warm: same session, no seed
    main.touched["pl-1"] = time.time() - 2 * 3600
    await said("and sounds")
    resumes.clear()
    await drive_with(r, ("planner", LIMITED), loop=False)  # cold, and the fresh session's first turn fails
    assert resumes == [("planner", None)] and db.get_run(r)["planner_session"] == "pl-1"  # so the retry is seeded again
    resumes.clear()
    await drive_with(r, ("planner", {"text": "ok\nSTATUS: NEED_ADITYA", "session_id": "pl-2", "usage": {"ctx": 9000}}), loop=False)
    seed, new = prompts[0].split("New for you now:")
    assert resumes == [("planner", None)] and db.get_run(r)["planner_session"] == "pl-2"
    assert "NOTES: chess" in seed and "Aditya: add a clock" in seed and "Planner (you): clock it is" in seed
    assert "Planner (you): plan" in seed  # its last message before the notes stays word for word
    assert "build chess" not in seed and "Aditya: and sounds" in new and "and sounds" not in seed  # notes cover the old chat
    assert db.all_("SELECT * FROM messages WHERE run_id=? AND role='planner'", r)[-1]["meta"]["new_session"]
    main.touched["pl-2"] = time.time() - 2 * 3600  # cold again, but small: the re-write is cheap, keep its memory
    await said("thanks")
    resumes.clear()
    await drive_with(r, ("planner", {"text": "np\nSTATUS: NEED_ADITYA", "session_id": "pl-2"}), loop=False)
    assert resumes == [("planner", "pl-2")]
    db.update_run(r, planner_handoff=None)  # no notes (asleep before the first ping): his words survive the cut
    old, main.SEED_CHARS = main.SEED_CHARS, 10
    try:
        seed = main.planner_seed(db.get_run(r))
    finally:
        main.SEED_CHARS = old
    assert "Aditya: build chess" in seed and "Planner (you): np" in seed and "clock it is" not in seed


async def test_full_planner_rolls_over_while_warm():
    r, t = new_run()
    full = {"ctx": main.PLANNER_ROLLOVER_TOKENS + 5000}
    await main.post(r, t, "aditya", "build chess")
    await drive_with(r, ("planner", {"text": "step 1: the board\nSTATUS: CONTINUE", "session_id": "pl-1", "usage": full}),
                     ("executor", {"text": "board done"}),
                     ("planner", {"text": "ROLL NOTES: board built, clock next", "session_id": "pl-1"}),  # the notes turn
                     ("planner", {"text": "boom", "is_error": True}))  # the fresh session's first turn fails
    assert db.get_run(r)["planner_session"] == "pl-1" and prompts[2] == main.HANDOFF_PROMPT
    assert "ROLL NOTES" not in "".join(m["content"] for m in db.all_("SELECT content FROM messages WHERE run_id=?", r))
    resumes.clear()
    await drive_with(r, ("planner", {"text": "step 2\nSTATUS: NEED_ADITYA", "session_id": "pl-2", "usage": {"ctx": 9000}}))
    seed, new = prompts[0].split("New for you now:")  # the retry reuses the notes instead of asking for them again
    assert resumes == [("planner", None)] and db.get_run(r)["planner_session"] == "pl-2"
    assert "ROLL NOTES" in seed and "Planner (you): step 1: the board" in seed and "board done" in new
    assert sum("handoff notes" in m["content"] for m in db.all_("SELECT content FROM messages WHERE run_id=? AND role='system'", r)) == 1
    await main.post(r, t, "aditya", "nice")
    resumes.clear()
    await drive_with(r, ("planner", {"text": "ta\nSTATUS: NEED_ADITYA", "session_id": "pl-2"}), loop=False)
    assert resumes == [("planner", "pl-2")]  # small again: no more rollovers


async def test_round_cap_pauses_and_resume_grants_more():
    r, t = new_run()
    db.update_run(r, round=main.MAX_ROUNDS)  # an old run that used up its rounds
    await main.post(r, t, "planner", "next\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r)  # cap hit: no executor turn, paused (not a dead end)
    assert db.get_run(r)["status"] == "paused" and "Resume for" in db.all_(
        "SELECT content FROM messages WHERE run_id=? ORDER BY id", r)[-1]["content"]
    script[:] = [("executor", {"text": "did it"}), ("planner", {"text": "ok\nSTATUS: DONE"})]
    await main.control(r, "resume")
    await main.drivers[r]
    assert not script and db.get_run(r)["round"] == main.MAX_ROUNDS + 1 and db.get_run(r)["status"] == "done"


async def test_side_thread_changes_reach_the_next_instruction():
    r, t = new_run()
    p = await main.post(r, t, "planner", "plan\nSTATUS: NEED_ADITYA", {"status": "NEED_ADITYA"})
    b = await main.branch(r, main.Branch(message_id=p["id"]))
    script[:] = [("planner", {"text": "Sounds good.\n\n**FOR MAIN:** Make the board dark green."}),
                 ("planner", {"text": "Noted.\nSTATUS: NEED_ADITYA"})]  # the main Planner acknowledging it
    prompts.clear()
    main.busy_threads.add(b["id"])
    await main.branch_turn(r, b, "make the board dark green")
    assert "Nothing you write here reaches the Executor" in prompts[0] and "Main loop: discussing" in prompts[0]
    if r in main.drivers:
        await main.drivers[r]
    assert not script and "Fold this into the Executor's next instruction:\n\nMake the board dark green." in prompts[1]
    script[:] = [("planner", {"text": "Just an answer."})]  # no FOR MAIN: nothing forwarded
    await main.branch_turn(r, {**b, "planner_session": "s"}, "why?")
    assert roles(r).count("aditya") == 1


async def test_message_sent_mid_reply_is_not_lost():
    r, t = new_run()
    await main.post(r, t, "aditya", "first")
    late = lambda cwd, kw: db.add_message(r, t, "aditya", "also this", None)  # lands while the Planner is writing
    await drive_with(r, ("planner", {"text": "a\nSTATUS: NEED_ADITYA", "side_effect": late}),
                     ("planner", {"text": "b\nSTATUS: NEED_ADITYA"}), loop=False)
    assert "Aditya: also this" in prompts[1] and "Aditya: first" not in prompts[1]


async def test_activity_steps_kept_in_order():
    r, t = new_run()
    await main.post(r, t, "aditya", "hi")

    async def turn(role, prompt, cwd, **kw):
        await kw["on_text"]("Looking at the code.")
        await kw["on_tool"]("Read: a.py")
        assert main.speaking[t]["steps"] == [["text", "Looking at the code."], ["tool", "Read: a.py"]]  # live, for a reload
        await kw["on_text"]("All good.\nSTATUS: NEED_ADITYA")
        return {"session_id": None, "tools": ["Read: a.py"], "is_error": False, "limited": None, "model_error": False,
                "model": None, "text": "All good.\nSTATUS: NEED_ADITYA"}

    main.run_turn = turn
    try:
        await main.drive(r)
    finally:
        main.run_turn = fake_turn
    last = db.one("SELECT * FROM messages WHERE run_id=? AND role='planner'", r)
    assert last["meta"]["steps"] == [["text", "Looking at the code."], ["tool", "Read: a.py"]]  # final text not doubled


async def test_cut_off_executor_continues_its_session():
    async def cut_run():
        r, t = new_run()
        await main.post(r, t, "planner", "do it\nEXECUTOR: FRESH\nSTATUS: CONTINUE", {"status": "CONTINUE"})
        await drive_with(r, ("executor", {**LIMITED, "session_id": "cut-1"}))
        main.touched["cut-1"] = time.time() - 5 * 3600  # the limit took hours to reset: cold
        resumes.clear()
        return r, t

    r, t = await cut_run()
    await drive_with(r, ("executor", {**LIMITED, "session_id": "cut-1"}))  # cut off a second time
    await drive_with(r, ("executor", {"text": "did it", "session_id": "cut-1"}), DONE)
    assert [x for x in resumes if x[0] == "executor"] == [("executor", "cut-1")] * 2
    assert prompts[0].startswith(main.CUT_SAME + "do it")
    assert db.get_run(r)["executor_cut"] is None and db.get_run(r)["round"] == 1

    r, t = await cut_run()  # Aditya steps in while it's paused: the new instruction still lands in the cut-off session
    await main.post(r, t, "planner", "do it in blue\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", {"text": "did it", "session_id": "cut-1"}), DONE)
    assert resumes[0] == ("executor", "cut-1") and prompts[0].startswith(main.CUT_NEW + "do it in blue")

    r, t = await cut_run()  # the session is gone from disk: fresh, but told to pick up the edits
    await drive_with(r, ("executor", {"text": "", "is_error": True, "no_session": True}),
                     ("executor", {"text": "did it", "session_id": "cut-2"}), DONE)
    assert resumes[:2] == [("executor", "cut-1"), ("executor", None)] and prompts[1].startswith(main.CUT_LOST + "do it")
    assert db.get_run(r)["round"] == 1 and db.get_run(r)["executor_session"] == "cut-2"


def last_system(r):
    return [m for m in db.all_("SELECT * FROM messages WHERE run_id=? AND role='system' ORDER BY id", r)][-1]


CRASH = {"text": "API Error: 500", "is_error": True, "started": True, "usage": {"read": 5, "written": 1, "out": 2, "ctx": 9}}
NO_START = {"text": "claude.exe is not compatible with this version of Windows", "is_error": True, "started": False}


async def test_crash_retried_once_then_pauses_uncounted():
    async def fresh_run():
        r, t = new_run()
        await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
        resumes.clear()
        return r, commits(r)

    r, before = await fresh_run()  # mid-turn crash, the retry continues the session and works
    await drive_with(r, ("executor", {**CRASH, "session_id": "c-1"}), ("executor", {"text": "did it", "session_id": "c-1"}), DONE)
    assert resumes[:2] == [("executor", None), ("executor", "c-1")] and prompts[1].startswith(main.CUT_SAME)
    assert prompts[1].count("[Round 1.") == 1 and db.get_run(r)["round"] == 1 and commits(r) == str(int(before) + 1)

    r, before = await fresh_run()  # crashes twice: paused, not a round, no commit, nothing for the Planner to review
    await drive_with(r, ("executor", {**CRASH, "session_id": "c-2"}), ("executor", {**CRASH, "session_id": "c-2"}))
    run = db.get_run(r)
    assert (run["status"], run["round"], commits(r)) == ("paused", 0, before) and "executor" not in roles(r)
    assert "crashed twice" in last_system(r)["content"] and last_system(r)["meta"]["usage"]["out"] == 2
    resumes.clear()
    await drive_with(r, ("executor", {"text": "did it", "session_id": "c-2"}), DONE)  # Resume continues it
    assert resumes[0] == ("executor", "c-2") and db.get_run(r)["round"] == 1

    r, before = await fresh_run()  # claude itself didn't start (mid-update): run again as if nothing happened
    await drive_with(r, ("executor", NO_START), ("executor", {"text": "did it"}), ("planner", NO_START), DONE)
    assert prompts[1] == prompts[0] and db.get_run(r)["status"] == "done"

    r, before = await fresh_run()  # it crashes after Aditya pressed Pause: no retry, still uncounted
    pause = lambda cwd, kw: main.want_loop.__setitem__(r, False)
    await drive_with(r, ("executor", {**CRASH, "session_id": "c-3", "side_effect": pause}))
    assert (db.get_run(r)["status"], db.get_run(r)["round"]) == ("paused", 0) and "twice" not in last_system(r)["content"]


async def test_crash_then_limit_and_pause_then_limit():
    r, t = new_run()
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, ("executor", {**CRASH, "session_id": "c-4"}), ("executor", {**limited_for(60), "session_id": "c-4"}))
    assert db.get_run(r)["auto_resume_at"] and last_system(r)["meta"]["limit"]  # the retry hit a limit: auto-resume as usual
    await main.cancel_auto_resume(r)
    pause = lambda cwd, kw: main.want_loop.__setitem__(r, False)
    await drive_with(r, ("executor", {**limited_for(60), "session_id": "c-4", "side_effect": pause}))
    assert db.get_run(r)["auto_resume_at"] is None and r not in main.auto_resumes  # he paused it: it stays paused
    assert "Resume after the reset" in last_system(r)["content"]


async def test_planner_gets_prompting_notes_for_the_executors_model():
    def go(text, **kw):
        return ("planner", {"text": f"{text}\nSTATUS: CONTINUE", "session_id": "n-1", "model": "claude-opus-5-6", **kw})

    def end(**kw):
        return ("planner", {"text": "x\nSTATUS: NEED_ADITYA", "session_id": "n-1", "model": "claude-opus-5-6", **kw})

    r, t = new_run()
    await main.set_models(r, main.Models(planner_model="opus", executor_model="claude-sonnet-5-6"))
    await main.post(r, t, "aditya", "plan it")
    await drive_with(r, end(), loop=False)
    assert "NOTES FOR" not in prompts[0]  # planning: no instructions yet, so no notes
    db.update_run(r, status="running")
    await main.post(r, t, "system", "Start.", {"to_planner": True})
    ex = ("executor", {"text": "ok", "model": "claude-sonnet-5-6"})
    await drive_with(r, go("one"), ex, end())
    assert "Claude Sonnet 5.6" in prompts[0] and "- NOTES FOR sonnet-5-6" in prompts[0]
    assert "NOTES FOR" not in prompts[2]  # the session already has them
    assert db.all_("SELECT * FROM messages WHERE run_id=? AND role='planner'", r)[-1]["meta"]["style"] == "sonnet-5-6"

    async def say(text, *turns):
        await main.post(r, t, "aditya", text)
        await drive_with(r, *turns)
        return prompts[0]

    await main.set_models(r, main.Models(planner_model="opus", executor_model="haiku"))  # alias, never run: newest notes
    assert "NOTES FOR haiku-5-5" in await say("a", end())
    assert "NOTES FOR" not in await say("b", end())
    await main.set_models(r, main.Models(planner_model="opus", executor_model="opus"))  # alias the Planner has resolved
    assert "NOTES FOR opus-5-6" in await say("c", end(is_error=True))
    assert "NOTES FOR opus-5-6" in await say("d", end())  # the failed turn may not have kept them: sent again
    await main.set_models(r, main.Models(planner_model="opus", executor_model="claude-opus-4-1"))  # no notes for it
    assert "NOTES FOR" not in await say("e", end())
    await main.set_models(r, main.Models(planner_model="opus", executor_model="claude-sonnet-5-6"))
    main.touched["n-1"] = time.time() - 5 * 3600
    assert "NOTES FOR sonnet-5-6" in await say("f", end(session_id="n-2", usage={"ctx": 90_000}))
    main.touched["n-2"] = time.time() - 5 * 3600  # cold: a fresh session needs them again
    assert "NOTES FOR sonnet-5-6" in await say("g", end(session_id="n-3"))


async def test_default_model_resolves_from_history():
    r, t = new_run()
    db.conn.execute("DELETE FROM messages WHERE json_extract(meta_json, '$.asked')=''")
    assert main.model_slug(db.get_run(r), "executor") is None  # nothing has run yet: no guess
    await main.post(r, t, "planner", "x", {"model": "claude-opus-5-5"})  # stored before `asked` existed
    assert main.model_slug(db.get_run(r), "executor") == "opus-5-5"
    await main.post(r, t, "planner", "x", {"model": "claude-opus-5-6", "asked": ""})
    await main.post(r, t, "executor", "x", {"model": "claude-haiku-5-5", "asked": "haiku"})
    assert main.model_slug(db.get_run(r), "executor") == "opus-5-6"
    db.update_run(r, executor_model="nonsense")
    assert main.model_slug(db.get_run(r), "executor") is None


async def test_notes_made_once_for_a_new_model():
    s, calls = main.style, []
    old = s.fetch, s.run_turn, s.MADE
    answer = {"text": "- a\n- b\n- c\nSTATUS: DONE", "is_error": False}

    async def turn(role, prompt, cwd, **kw):
        calls.append(prompt)
        await asyncio.sleep(0.01)
        return answer

    s.MADE, s.run_turn, s.fetch = os.path.join(tmp, "notes"), turn, lambda slug: f"PAGE {slug}"
    try:
        assert await asyncio.gather(*(real_ensure("opus-9") for _ in range(3))) == ["- a\n- b\n- c"] * 3
        assert len(calls) == 1 and calls[0].endswith("PAGE opus-9") and s.newest("opus") == "opus-9"
        answer = {"text": "You've hit your limit", "is_error": True}
        assert await real_ensure("opus-10") is None and await real_ensure("opus-10") is None and len(calls) == 2  # no hammering
        s.failed["opus-10"] -= s.RETRY + 1
        answer = {"text": "- a\n- b\n- c", "is_error": False}
        assert await real_ensure("opus-10") and len(calls) == 3  # later it's tried again

        def offline(slug):
            raise OSError("no network")
        s.fetch = offline
        assert await real_ensure("opus-11") is None and len(calls) == 3
        assert "smallest change" in await real_ensure("sonnet-5-6")  # shipped: no fetch, no turn
    finally:
        s.fetch, s.run_turn, s.MADE = old


async def test_limits_recorded_for_display_only():
    main.limits.clear()
    await main.record_limits({"status": "allowed"})
    assert not main.get_limits()  # nothing known yet
    w = lambda used, at: {"utilization": used, "resetsAt": at, "status": "allowed"}
    await main.record_limits({"status": "allowed", "unifiedWindows": {"five_hour": w(0.99, 100), "seven_day": w(0, 900), "x": None}})
    assert main.get_limits()["windows"] == {"five_hour": {"used": 0.99, "resets_at": 100}, "seven_day": {"used": 0, "resets_at": 900}}
    await main.record_limits({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 100})
    assert main.get_limits()["windows"]["five_hour"]["used"] == 1 and main.get_limits()["windows"]["seven_day"]["used"] == 0
    await main.record_limits({"status": "rejected", "rateLimitType": "seven_day", "errorCode": "credits_required"})
    assert main.get_limits()["windows"]["seven_day"]["used"] == 0  # a model that isn't on the plan
    assert db.kv_get("limits") == main.get_limits()  # survives a restart
    r, t = new_run()  # at 100%, a running loop still isn't paused by us
    await main.post(r, t, "planner", "do it\nSTATUS: CONTINUE", {"status": "CONTINUE"})
    await drive_with(r, OK, DONE)
    assert db.get_run(r)["status"] == "done"


async def test_db_shared_by_threads():
    r, t = new_run()
    for i in range(20):
        db.add_message(r, t, "system", f"m{i}")

    def hammer(n):
        for i in range(300):
            assert db.get_run(r)["id"] == r and db.get_run(-n) is None
            assert len(db.all_("SELECT * FROM messages WHERE run_id=?", r)) == 20
            db.update_run(r, name=f"n{n}")
    await asyncio.gather(*(asyncio.to_thread(hammer, n) for n in range(1, 9)))


async def run_all():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            await fn()
            print("ok", name)


if __name__ == "__main__":
    asyncio.run(run_all())
