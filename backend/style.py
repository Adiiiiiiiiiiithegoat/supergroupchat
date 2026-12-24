"""Notes on how to write instructions for each Claude model, distilled from Anthropic's per-model prompting pages.
Shipped ones are in prompts/models/<slug>.md; for a model without one, ensure() fetches Anthropic's page and has a
one-off Sonnet turn distil it into data/model-notes/<slug>.md. Self-check: python -m backend.style"""
import asyncio
import os
import re
import tempfile
import time
import urllib.error
import urllib.request

from .agents import ROOT, run_turn, strip_status

SHIPPED = os.path.join(ROOT, "prompts", "models")
MADE = os.path.join(ROOT, "data", "model-notes")
URL = "https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-{}.md"
RETRY = 3600  # seconds before trying again after a failure (no page yet, offline, usage limit)
MODEL_RE = re.compile(r"(?:^|claude-)(opus|sonnet|haiku|fable)-(\d{1,2})(?:-(\d{1,2}))?(?=$|[-\[@])")
failed: dict[str, float] = {}  # slug -> when making its notes last failed
locks: dict[str, asyncio.Lock] = {}
DISTIL = """[From sgc. No tools; this isn't a project turn.] Below is Anthropic's guide to prompting one Claude model. \
Distil it into notes for someone who writes task instructions for a coding agent running on that model.
- 5 to 10 bullets, each starting with "- ", one or two plain sentences: how to word or scope an instruction, and why.
- Only what the page says. Skip everything the instruction writer can't control: API parameters, effort levels, \
headers, system prompts, caching, refusals, UI.
- Output the bullets only: no heading, no intro, no STATUS or SUMMARY line.

"""


def slug(model):
    """'claude-opus-5-6[1m]' -> 'opus-5-6'; None for an alias like 'opus' or an unknown name."""
    m = MODEL_RE.search(model or "")
    return "-".join(p for p in m.groups() if p) if m else None


def title(s):
    family, *version = s.split("-")
    return f"Claude {family.capitalize()} {'.'.join(version)}"


def newest(family):
    """The newest model of a family that has notes: the best guess for an alias that hasn't run yet."""
    have = {f[:-3] for d in (SHIPPED, MADE) if os.path.isdir(d) for f in os.listdir(d)
            if f.endswith(".md") and f.startswith(family + "-")}
    return max(have, key=lambda s: [int(n) for n in s.split("-")[1:]], default=None)


def load(s):
    for d in (SHIPPED, MADE):
        try:
            with open(os.path.join(d, f"{s}.md"), encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            pass
    return None


def fetch(s):
    req = urllib.request.Request(URL.format(s), headers={"User-Agent": "docs-fetch/1.0"})  # the default one gets a 403
    with urllib.request.urlopen(req, timeout=15) as r:
        page = r.read(400_000).decode("utf-8", "replace")
    if "Prompting Claude" not in page[:500]:  # a soft 404 or a login page
        raise ValueError("not a prompting page")
    return page


def clean(text):
    """The bullets of a distilled page, or None if the turn gave something else."""
    bullets = [l.rstrip() for l in strip_status(text or "").splitlines() if l.startswith("- ")][:12]
    out = "\n".join(bullets)
    return out if len(bullets) >= 3 and len(out) <= 6000 else None


async def ensure(s):
    """Notes for a model, made on first use. None if there are none to be had; never raises, so the loop goes on."""
    async with locks.setdefault(s, asyncio.Lock()):
        if notes := load(s):
            return notes
        if time.time() - failed.get(s, 0) < RETRY:
            return None
        try:
            page = await asyncio.to_thread(fetch, s)
            with tempfile.TemporaryDirectory(prefix="sgc-notes-", ignore_cleanup_errors=True) as tmp:
                res = await run_turn("planner", DISTIL + page, tmp, model="sonnet")
            notes = None if res["is_error"] else clean(res["text"])
            if not notes:
                raise ValueError(f"unusable notes: {res['text'][:200]!r}")
            os.makedirs(MADE, exist_ok=True)
            path = os.path.join(MADE, f"{s}.md")
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write(notes + "\n")
            os.replace(path + ".tmp", path)
            print(f"[sgc] made prompting notes for {s}", flush=True)
            return notes
        except Exception as e:
            failed[s] = time.time()
            print(f"[sgc] no prompting notes for {s}: {e!r}", flush=True)
            return None


if __name__ == "__main__":
    for name, want in {"claude-opus-5-6": "opus-5-6", "opus-5-6": "opus-5-6", "claude-opus-5-6[1m]": "opus-5-6",
                       "claude-haiku-4-5-20251001": "haiku-4-5", "claude-opus-5-20260101": "opus-5",
                       "us.anthropic.claude-sonnet-5-6": "sonnet-5-6", "claude-fable-5": "fable-5",
                       "opus": None, "opus[1m]": None, "": None, None: None, "gpt-5-6": None}.items():
        assert slug(name) == want, (name, slug(name))
    assert title("opus-5-6") == "Claude Opus 5.6" and title("fable-5") == "Claude Fable 5"
    for f in os.listdir(SHIPPED):
        assert clean(load(f[:-3])) == load(f[:-3]), f  # shipped notes are in the same shape as made ones
    assert newest("opus") == "opus-5-6" and newest("nope") is None
    assert clean("Here you go:\n- a\n- b\n- c\nSUMMARY: x\nSTATUS: DONE") == "- a\n- b\n- c"
    assert clean("I can't do that.") is None and clean("") is None and clean("- x\n" * 2) is None
    print("ok")
