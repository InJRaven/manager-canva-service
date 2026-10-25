"""P0 survey: log in to Canva by hand in a real Chromium-based browser, then
capture the session as Playwright storage_state.

Canva refuses to send the login code to Playwright's bundled Chromium
(error RRS-...), so the login happens with no automation attached. While the
human logs in, this script only polls the DevTools HTTP endpoint for tab URLs;
it attaches over CDP once a logged-in Canva tab appears.

    uv run python tools/p0_cdp_capture.py [session-name] [path-to-browser.exe]
"""
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BROWSER = Path.home() / "AppData/Local/Thorium/Application/thorium.exe"
PORT = 9333
LOGIN_TIMEOUT_SECONDS = 20 * 60
LOGGED_OUT_PATH = re.compile(r"^/(login|signup|signin|oauth)", re.I)


def canva_tab_urls():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json", timeout=3) as resp:
            tabs = json.load(resp)
    except Exception:
        return []
    return [t["url"] for t in tabs if t.get("type") == "page" and "canva.com/" in t.get("url", "")]


def is_logged_in_url(url):
    if not url.startswith("https://www.canva.com/"):
        return False
    return not LOGGED_OUT_PATH.match("/" + url.split("canva.com/", 1)[1])


def main():
    session = sys.argv[1] if len(sys.argv) > 1 else "p0"
    browser = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_BROWSER
    profile_dir = ROOT / "secrets" / f"{session}_browser_profile"
    state_file = ROOT / "secrets" / f"storage_state_{session}.json"
    profile_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([
        str(browser),
        f"--remote-debugging-port={PORT}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "https://www.canva.com/login",
    ])
    print("Browser opened; log in by hand.", flush=True)

    deadline = time.time() + LOGIN_TIMEOUT_SECONDS
    stable_since = None
    while time.time() < deadline:
        if proc.poll() is not None:
            print("BROWSER_CLOSED before login finished")
            return 1
        if any(is_logged_in_url(u) for u in canva_tab_urls()):
            stable_since = stable_since or time.time()
            if time.time() - stable_since >= 8:
                break
        else:
            stable_since = None
        time.sleep(2)
    else:
        print("TIMEOUT: tab urls:", canva_tab_urls())
        return 1

    with sync_playwright() as p:
        cdp = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        cdp.contexts[0].storage_state(path=str(state_file))
        cookies = cdp.contexts[0].cookies("https://www.canva.com")
        print("LOGGED_IN; canva cookies:", len(cookies), "; state:", state_file)
    # Browser stays open on purpose so the human can keep the session alive.
    return 0


if __name__ == "__main__":
    sys.exit(main())
