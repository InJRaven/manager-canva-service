"""Decisive: intercept+abort the browser's own assess request (keeping its
one-time tokens unspent), then replay that EXACT body over plain HTTP.

  replay assess -> A:"B"  : assess is replayable; headless just needs to build
                            the same body + Node-minted tokens.
  replay assess -> A:"C"  : the assess tokens are bound to the browser's request
                            context (not liftable); browser mint stays required.

    run from tools/:  uv run python p0_assess_handoff.py
"""
import json
import time
from pathlib import Path

import invite_lib as L
from curl_cffi import requests as cffi

BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
BASE = "https://www.canva.com/_ajax"


def main():
    p, ctx, page = L.connect()
    captured = {}
    try:
        def handle(route):
            req = route.request
            if req.method == "POST" and "requestriskscoring/assess" in req.url:
                captured["body"] = req.post_data
                captured["headers"] = dict(req.headers)
                route.abort("blockedbyclient")
                return
            route.continue_()

        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        page.route("**/requestriskscoring/assess", handle)
        # open invite dialog -> triggers assess
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)
        page.locator("input[placeholder*='email' i]").first.fill(EMAIL)
        page.wait_for_timeout(600)
        # picking role triggers assess too; just confirm to force it
        for name in ["Confirm and invite", "Invite", "Confirm"]:
            b = page.get_by_role("button", name=name)
            if b.count():
                b.first.click()
                break
        deadline = time.time() + 20
        while "body" not in captured and time.time() < deadline:
            page.wait_for_timeout(300)
        page.unroute("**/requestriskscoring/assess", handle)

        if "body" not in captured:
            print(json.dumps({"err": "assess never fired"}))
            return

        ck = L._cookies(ctx)
        hdr = captured["headers"]
        keep = ("content-type", "x-canva-brand", "x-canva-authz", "x-canva-request",
                "x-canva-app", "x-canva-locale", "x-canva-user", "x-canva-active-user",
                "x-canva-accept-prefix", "x-canva-analytics", "user-agent", "referer")
        send = {k: v for k, v in hdr.items() if k.lower() in keep}
        r = cffi.post(f"{BASE}/requestriskscoring/assess", data=captured["body"],
                      headers=send, cookies=ck, impersonate="chrome", timeout=30)
        t = r.text
        i = t.find("{")
        j = json.loads(t[i:]) if i >= 0 else {}
        out = {
            "replay_status": r.status_code,
            "assess_A": j.get("A"),
            "assessId": j.get("F"),
            "has_RRS": "security reasons" in t,
            "verdict": ("ASSESS REPLAYABLE (A=B) -> headless viable"
                        if j.get("A") == "B" else
                        "ASSESS BOUND (A=C) -> browser mint required for assess"),
        }
        print(json.dumps(out, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
