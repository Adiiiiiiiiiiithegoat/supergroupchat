"""Full-page screenshots at desktop and phone width, for the Planner's visual review.

    python tools/screenshot.py <url-or-html-file> <name>

Run from the workspace, as a plain single command: the backend already sets SGC_ROUND for each Executor round, and
an env-var prefix, `cd ... &&` or `;` chain would not match the Executor's allowlist and gets blocked.
Saves .sgc/screenshots/round-<N>-<name>-1440.png and -390.png and prints the paths, plus any page errors.
"""
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

VIEWPORTS = {"1440": {"width": 1440, "height": 900}, "390": {"width": 390, "height": 844}}


def main(target, name):
    if re.match(r"https?://", target):
        url = target
    elif Path(target).is_file():
        url = Path(target).resolve().as_uri()
    else:
        sys.exit(f"not a URL or an existing file: {target}")
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "page"
    out = Path.cwd() / ".sgc" / "screenshots"
    out.mkdir(parents=True, exist_ok=True)
    rnd = os.getenv("SGC_ROUND", "0")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            for label, size in VIEWPORTS.items():
                mobile = label == "390"
                page = browser.new_page(viewport=size, is_mobile=mobile, has_touch=mobile)
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: m.type == "error" and errors.append(m.text))
                page.goto(url, wait_until="networkidle", timeout=30000)
                path = out / f"round-{rnd}-{name}-{label}.png"
                page.screenshot(path=path, full_page=True)
                print(path)
                for e in dict.fromkeys(errors):
                    print(f"  page error ({label}px): {e[:300]}")
                page.close()
        finally:
            browser.close()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
