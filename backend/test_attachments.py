"""Attachment upload/serve checks against the real app. Run: python -m backend.test_attachments"""
import os
import tempfile

from .test_auth import ORIGIN, client, login, tmp  # sets up env + a temp db before the app is imported
from . import main  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
PDF = b"%PDF-1.4\n%%EOF\n"
WEBP = b"RIFF\x10\0\0\0WEBPVP8 " + b"\0" * 16


def setup():
    c = client()
    assert login(c).status_code == 303
    run = c.post("/api/runs", json={"workspace": tempfile.mkdtemp(dir=tmp)}).json()
    return c, run["id"], run["workspace"]


def up(c, rid, data, name="x.png"):
    return c.post(f"/api/runs/{rid}/attachments", params={"name": name}, content=data)


def test_types_by_content():
    c, rid, ws = setup()
    for data, ext in ((PNG, "png"), (b"\xff\xd8\xff\xe0" + b"\0" * 8, "jpg"), (b"GIF89a" + b"\0" * 8, "gif"),
                      (WEBP, "webp"), (PDF, "pdf")):
        r = up(c, rid, data, "renamed.txt")  # the name doesn't matter, the bytes do
        assert r.status_code == 200, r.text
        a = r.json()
        assert a["file"].endswith("." + ext) and a["name"] == "renamed.txt" and a["kind"] == ("pdf" if ext == "pdf" else "image")
        assert open(os.path.join(ws, ".sgc", "attachments", a["file"]), "rb").read() == data
    for bad in (b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"<html>x</html>", b"MZ\x90\0", b"", b"RIFF\0\0\0\0WAVE"):
        assert up(c, rid, bad, "evil.png").status_code == 415, bad
    assert up(c, rid, PNG, "..\\..\\secret.png").json()["name"] == "secret.png"  # display name only, never a path


def test_size_limit():
    c, rid, _ = setup()
    assert up(c, rid, PNG + b"\0" * (main.ATT_MAX - len(PNG))).status_code == 200  # exactly 20MB
    assert up(c, rid, PNG + b"\0" * (main.ATT_MAX - len(PNG) + 1)).status_code == 413

    def chunks():  # no Content-Length: the cap must hold while streaming
        yield PNG
        for _ in range(21):
            yield b"\0" * (1024 * 1024)
    r = c.post(f"/api/runs/{rid}/attachments", content=chunks())
    assert r.status_code == 413, r.status_code


def test_serve_and_traversal():
    c, rid, ws = setup()
    a = up(c, rid, PNG).json()
    r = c.get(f"/api/runs/{rid}/files/attachments/{a['file']}")
    assert (r.status_code, r.content, r.headers["content-type"]) == (200, PNG, "image/png")
    assert r.headers["x-content-type-options"] == "nosniff"
    # a file the agent left next to them that isn't an image/PDF type is never served (no html from our origin)
    open(os.path.join(ws, ".sgc", "attachments", "x.html"), "w").write("<script>alert(1)</script>")
    open(os.path.join(ws, "secret.png"), "wb").write(PNG)
    os.makedirs(os.path.join(ws, ".sgc", "screenshots"), exist_ok=True)
    open(os.path.join(ws, ".sgc", "screenshots", "round-1-home-390.png"), "wb").write(PNG)
    assert c.get(f"/api/runs/{rid}/files/screenshots/round-1-home-390.png").status_code == 200
    for path in ("attachments/x.html", "attachments/..%2F..%2Fsecret.png", "attachments/..%5C..%5Csecret.png",
                 "..%2Fsecret.png", "attachments/%2E%2E/%2E%2E/secret.png", "logs/x.png", ".sgc/secret.png",
                 "attachments/C:%5CWindows%5Cwin.ini", "attachments/.gitignore", f"attachments/{a['file']}%0A"):
        assert c.get(f"/api/runs/{rid}/files/{path}").status_code == 404, path
    assert c.get(f"/api/runs/{rid}/files/attachments/../../secret.png").status_code in (404, 405)  # normalised away
    assert c.get(f"/api/runs/999/files/attachments/{a['file']}").status_code == 404  # another run's id
    for f in ("../secret.png", "..\\secret.png", "x.html", "", "a/b.png", "secret.png\n"):
        assert main.att_path(ws, "attachments", f) is None, f


def test_message_attachments():
    c, rid, ws = setup()
    a = up(c, rid, PNG, "shot.png").json()
    assert c.post(f"/api/runs/{rid}/message", json={"text": "", "attachments": [{"file": "../../secret.png"}]}).status_code == 400
    assert c.post(f"/api/runs/{rid}/message", json={"text": ""}).status_code == 400
    main.kick = lambda run_id: None  # don't start a real planner turn
    r = c.post(f"/api/runs/{rid}/message", json={"text": "", "attachments": [{"file": a["file"], "name": "shot.png"}]})
    assert r.status_code == 200
    msg = c.get(f"/api/runs/{rid}").json()["messages"][-1]
    assert msg["meta"]["attachments"] == [{"folder": "attachments", "file": a["file"], "name": "shot.png", "kind": "image"}]
    prompt = main.planner_prompt([msg], ws)
    assert os.path.join(ws, ".sgc", "attachments", a["file"]) in prompt and "Read" in prompt
    assert open(os.path.join(ws, ".sgc", ".gitignore")).read() == "attachments/\nscreenshots/\nlogs/\n"
    assert ".sgc/attachments/" in open(os.path.join(ws, ".gitignore")).read()
    os.remove(os.path.join(ws, ".gitignore"))  # an older workspace: .sgc/.gitignore alone keeps uploads out
    st = main.git(ws, "status", "--porcelain", "-uall")[0]
    assert st.split() == ["D", ".gitignore", "??", ".sgc/.gitignore"], st


def test_auth_required():
    c, rid, _ = setup()
    a = up(c, rid, PNG).json()
    anon = client()
    assert up(anon, rid, PNG).status_code == 401
    assert anon.get(f"/api/runs/{rid}/files/attachments/{a['file']}").status_code == 401
    other_origin = client()
    login(other_origin)
    other_origin.headers["origin"] = "https://evil.example"
    assert up(other_origin, rid, PNG).status_code == 403
    assert ORIGIN  # same-origin requests above passed with it


def run_all():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


if __name__ == "__main__":
    run_all()
