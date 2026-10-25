"""P0 test (a), correct path: pick "Team brand designer" in the dialog BEFORE
confirming, so the browser mints a token block that matches a role-C payload.
Then intercept+abort+replay over HTTP. One request, no separate update.

    run from tools/:  uv run python p0_direct_c_test.py
"""
import json
import time

import invite_lib as L
from curl_cffi import requests as cffi

BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
BASE = "https://www.canva.com/_ajax"


def role_of(brand, email, cookies):
    for inv in L.pending(brand, cookies):
        if inv["email"] == email:
            return inv["role"]
    return None


def create_designer(page, ctx, email, timeout_s=25):
    captured = {}

    def handle(route):
        req = route.request
        if req.method == "POST" and "invitations/create" in req.url:
            captured["body"] = req.post_data
            captured["headers"] = dict(req.headers)
            route.abort("blockedbyclient")
            return
        route.continue_()

    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(4000)
    page.route("**/invitation/brand/invitations/create", handle)
    try:
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)
        # email
        for sel in ["input[placeholder*='email' i]", "textarea[placeholder*='email' i]"]:
            loc = page.locator(sel)
            if loc.count():
                loc.first.fill(email)
                break
        page.wait_for_timeout(600)
        # open the role dropdown (defaults to "Team member")
        trig = page.get_by_role("button", name="Team member")
        if trig.count():
            trig.first.click()
            page.wait_for_timeout(800)
            # pick brand designer from the opened menu
            opt = page.get_by_role("menuitem", name="Team brand designer")
            if not opt.count():
                opt = page.get_by_role("option", name="Team brand designer")
            if not opt.count():
                opt = page.get_by_role("button", name="Team brand designer")
            opt.first.click()
            page.wait_for_timeout(600)
        # confirm
        for name in ["Confirm and invite", "Invite", "Send invite", "Confirm"]:
            btn = page.get_by_role("button", name=name)
            if btn.count():
                btn.first.click()
                break
        deadline = time.time() + timeout_s
        while "body" not in captured and time.time() < deadline:
            page.wait_for_timeout(300)
    finally:
        page.unroute("**/invitation/brand/invitations/create", handle)

    if "body" not in captured:
        raise RuntimeError("create never fired")

    body = json.loads(captured["body"])
    minted_roles = [e.get("B") for e in body.get("A", [])]

    cookies = L._cookies(ctx)
    hdr = captured["headers"]
    keep = ("content-type", "x-canva-brand", "x-canva-authz", "x-canva-request",
            "x-canva-app", "x-canva-locale", "x-canva-user", "x-canva-active-user",
            "x-canva-accept-prefix", "x-canva-analytics", "user-agent", "referer")
    send = {k: v for k, v in hdr.items() if k.lower() in keep}
    r = cffi.post(f"{BASE}/invitation/brand/invitations/create",
                  data=captured["body"], headers=send, cookies=cookies,
                  impersonate="chrome", timeout=30)
    return r.status_code, r.text[:200], minted_roles


def main():
    p, ctx, page = L.connect()
    try:
        for _ in range(5):
            if role_of(BRAND, EMAIL, L._cookies(ctx)) is None:
                break
            L.delete(BRAND, EMAIL, L._cookies(ctx))
            time.sleep(2)
        sc, snip, minted = create_designer(page, ctx, EMAIL)
        time.sleep(1)
        final = role_of(BRAND, EMAIL, L._cookies(ctx))
        out = {
            "minted_roles_in_payload": minted,
            "create_status": sc,
            "resp_snippet": snip,
            "pending_role": final,
            "verdict": "DIRECT C OK (1 request)" if final == "C"
                       else "still not C",
        }
        print(json.dumps(out, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
