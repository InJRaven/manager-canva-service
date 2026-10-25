"""P0 handoff test: does the browser-minted anti-bot token block survive a
hand-off to a plain-HTTP client?

Plan: drive the real logged-in Canva browser (CDP) to open the Invite dialog,
type the test email, and click Confirm. Intercept the
`invitation/brand/invitations/create` request at the route layer, capture its
exact body + headers, and ABORT it so the one-time `B` token is never spent by
the browser. Immediately replay the identical body with curl_cffi (Chrome TLS
impersonation) + the same cookies.

  - HTTP replay -> 200 with an invitation: token B is portable, mint-then-POST
    works. The service can mint in a browser and send over HTTP.
  - HTTP replay -> 403 / RRS error: B is bound to the browser (JA3/timing), so
    the create must be fired from the browser itself.

Survey-only. Run against acc2 (has free slots):
    uv run python tools/p0_handoff_test.py
"""
import json
import sys
import time
from pathlib import Path

from curl_cffi import requests as cffi
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = 9333
TEST_EMAIL = "datpham03.work@gmail.com"
CREATE_URL = "https://www.canva.com/_ajax/invitation/brand/invitations/create"


def _find_people_page(ctx):
    for pg in ctx.pages:
        if "settings/people" in pg.url:
            return pg
    return None


def main():
    captured = {}

    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = b.contexts[0]
        page = _find_people_page(ctx)
        if page is None:
            print(json.dumps({"err": "no settings/people tab open"}))
            return 1

        def handle(route):
            req = route.request
            if req.method == "POST" and "invitations/create" in req.url:
                captured["url"] = req.url
                captured["headers"] = dict(req.headers)
                captured["body"] = req.post_data
                # Abort so the browser never spends the one-time B token.
                route.abort("blockedbyclient")
                return
            route.continue_()

        page.route("**/invitation/brand/invitations/create", handle)

        # Open the invite dialog.
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)

        # Fill the first email field. Dialog uses a placeholder like
        # "Enter email for person 1".
        filled = False
        for sel in [
            "input[placeholder*='email' i]",
            "input[placeholder*='Enter email' i]",
            "textarea[placeholder*='email' i]",
        ]:
            loc = page.locator(sel)
            if loc.count():
                loc.first.fill(TEST_EMAIL)
                filled = True
                break
        if not filled:
            print(json.dumps({"err": "email field not found in invite dialog"}))
            return 1

        page.wait_for_timeout(500)

        # Click Confirm and invite.
        for name in ["Confirm and invite", "Invite", "Send invite", "Confirm"]:
            btn = page.get_by_role("button", name=name)
            if btn.count():
                btn.first.click()
                break

        # Wait for the intercept to fire.
        deadline = time.time() + 20
        while "body" not in captured and time.time() < deadline:
            page.wait_for_timeout(300)

        if "body" not in captured:
            print(json.dumps({"err": "create request never fired; dialog flow changed"}))
            return 1

        # Grab cookies from the live browser for the HTTP replay.
        cookies = {c["name"]: c["value"] for c in ctx.cookies("https://www.canva.com")}

    # --- Replay the captured body over plain HTTP with Chrome TLS ---
    hdrs = captured["headers"]
    send_headers = {
        k: v
        for k, v in hdrs.items()
        if k.lower()
        in (
            "content-type",
            "x-canva-brand",
            "x-canva-authz",
            "x-canva-request",
            "x-canva-app",
            "x-canva-locale",
            "x-canva-user",
            "x-canva-active-user",
            "x-canva-accept-prefix",
            "x-canva-analytics",
            "user-agent",
            "referer",
        )
    }

    r = cffi.post(
        CREATE_URL,
        data=captured["body"],
        headers=send_headers,
        cookies=cookies,
        impersonate="chrome",
        timeout=30,
    )

    body_preview = r.text[:400]
    out = {
        "replay_status": r.status_code,
        "replay_body": body_preview,
        "verdict": (
            "PORTABLE (mint-then-POST works)"
            if r.status_code == 200 and '"A"' in r.text and "RRS" not in r.text
            else "BOUND to browser (must POST from browser)"
        ),
    }
    # Persist the captured request for later service work (gitignored secrets/).
    (ROOT / "secrets" / "p0_handoff_capture.json").write_text(
        json.dumps(
            {"url": captured["url"], "headers": hdrs, "body": captured["body"], "replay": out},
            indent=1,
        ),
        encoding="utf-8",
    )
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
