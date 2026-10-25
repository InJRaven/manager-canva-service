"""P0 test (a): can we invite straight as brand designer (C) in one request by
patching the role in the create body before the HTTP replay?

The anti-bot assess payload embeds the role (field B9). If token B is bound to
role, patching A[].B from "B" to "C" after minting will fail (RRS/403). If it
is not bound, Canva accepts C directly and we drop the separate update call.

    uv run python p0_rolec_test.py   (run from tools/)
"""
import json
import time

import invite_lib as L
from curl_cffi import requests as cffi

BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
BASE = "https://www.canva.com/_ajax"


def create_role_c(page, ctx, brand, email, timeout_s=25):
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
        field = None
        for sel in ["input[placeholder*='email' i]", "textarea[placeholder*='email' i]"]:
            loc = page.locator(sel)
            if loc.count():
                field = loc.first
                break
        field.fill(email)
        page.wait_for_timeout(500)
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

    # Patch role B -> C in the create body, keep the minted token block intact.
    body = json.loads(captured["body"])
    for entry in body.get("A", []):
        if entry.get("B") == "B":
            entry["B"] = "C"
    patched = json.dumps(body, separators=(",", ":"))

    cookies = L._cookies(ctx)
    hdr = captured["headers"]
    keep = ("content-type", "x-canva-brand", "x-canva-authz", "x-canva-request",
            "x-canva-app", "x-canva-locale", "x-canva-user", "x-canva-active-user",
            "x-canva-accept-prefix", "x-canva-analytics", "user-agent", "referer")
    send = {k: v for k, v in hdr.items() if k.lower() in keep}
    r = cffi.post(f"{BASE}/invitation/brand/invitations/create",
                  data=patched, headers=send, cookies=cookies,
                  impersonate="chrome", timeout=30)
    return r.status_code, r.text[:300]


def role_of(brand, email, cookies):
    for inv in L.pending(brand, cookies):
        if inv["email"] == email:
            return inv["role"]
    return None


def main():
    p, ctx, page = L.connect()
    try:
        ck = L._cookies(ctx)
        # Fully clear any pending for this email, confirm it is gone before minting.
        for _ in range(5):
            if role_of(BRAND, EMAIL, L._cookies(ctx)) is None:
                break
            L.delete(BRAND, EMAIL, L._cookies(ctx))
            time.sleep(2)
        pre = role_of(BRAND, EMAIL, L._cookies(ctx))
        print("pending before mint:", pre)
        sc, snippet = create_role_c(page, ctx, BRAND, EMAIL)
        time.sleep(1)
        final_role = role_of(BRAND, EMAIL, L._cookies(ctx))
        out = {
            "create_status": sc,
            "resp_snippet": snippet,
            "pending_role": final_role,
            "verdict": "DIRECT C OK (drop update)" if final_role == "C"
                       else "role NOT bound-as-C; keep create+update",
        }
        print(json.dumps(out, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
