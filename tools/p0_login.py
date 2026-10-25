"""P0 survey: open a headed browser, prefill the Canva test login, let a human
finish OTP/captcha, then keep the session in a persistent profile.

Survey-only tool. The service itself never logs in (plan §12.3).

    uv run python tools/p0_login.py
"""
import os
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = ROOT / "secrets" / "p0_profile"
STATE_FILE = ROOT / "secrets" / "storage_state_p0.json"
LOGIN_TIMEOUT_SECONDS = 15 * 60
LOGGED_OUT_PATH = re.compile(r"^/(login|signup|signin|oauth)", re.I)


def load_env(path):
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def try_fill(page, selectors, value):
    for selector in selectors:
        box = page.locator(selector).first
        try:
            if box.is_visible(timeout=1500):
                box.fill(value)
                return True
        except Exception:
            pass
    return False


def try_click(page, names):
    for name in names:
        button = page.get_by_role("button", name=re.compile(name, re.I)).first
        try:
            if button.is_visible(timeout=1500):
                button.click()
                return True
        except Exception:
            pass
    return False


def is_logged_in(page):
    url = page.url
    if not url.startswith("https://www.canva.com/"):
        return False
    path = "/" + url.split("canva.com/", 1)[1]
    return not LOGGED_OUT_PATH.match(path)


def main():
    env = load_env(ROOT / ".env.p0")
    email, password = env["P0_CANVA_EMAIL"], env["P0_CANVA_PASSWORD"]
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=False, viewport={"width": 1366, "height": 860}
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.canva.com/login", wait_until="domcontentloaded")
        time.sleep(4)

        if not is_logged_in(page):
            print("Prefilling login; finish any OTP/captcha in the browser window.")
            try_click(page, ["continue with email", "tiếp tục với email", "email"])
            time.sleep(2)
            if try_fill(page, ["input[type=email]", "input[name=email]", "input[inputmode=email]"], email):
                try_click(page, ["^continue$", "^tiếp tục$", "next", "log in"])
                time.sleep(3)
            if try_fill(page, ["input[type=password]"], password):
                try_click(page, ["log in", "đăng nhập", "^continue$", "^tiếp tục$"])

        deadline = time.time() + LOGIN_TIMEOUT_SECONDS
        stable_since = None
        while time.time() < deadline:
            if is_logged_in(page):
                stable_since = stable_since or time.time()
                if time.time() - stable_since >= 8:
                    break
            else:
                stable_since = None
            time.sleep(2)
        else:
            shot = ROOT / "screenshots" / "p0_login_timeout.png"
            shot.parent.mkdir(exist_ok=True)
            page.screenshot(path=str(shot))
            print("TIMEOUT: not logged in after", LOGIN_TIMEOUT_SECONDS, "s; url:", page.url, "; screenshot:", shot)
            ctx.close()
            return 1

        ctx.storage_state(path=str(STATE_FILE))
        print("LOGGED_IN", page.url)
        ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
