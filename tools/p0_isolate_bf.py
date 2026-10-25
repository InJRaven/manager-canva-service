"""Isolate which token blocks a headless assess.

Four combos of B (browser-minted vs Node-minted) x F (browser-captured-fresh vs
Node-minted), all sent via plain HTTP assess. Compare which pass (A:"B") vs
denied (A:"C"). This pins whether B, F, or both must come from a real browser.

    run from tools/:  uv run python p0_isolate_bf.py
"""
import json
import subprocess
from pathlib import Path

import invite_lib as L
from curl_cffi import requests as cffi

ROOT = Path(__file__).resolve().parent.parent
VM_DIR = ROOT.parent / "vm_port"
BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
ROLE = "C"
BASE = "https://www.canva.com/_ajax"


def node(script):
    r = subprocess.run(["node", script], cwd=str(VM_DIR), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"{script}: {r.stderr[:200]}")
    return r.stdout.strip()


def browser_mint_b(page):
    js = Path("mint_b_browser.js").read_text(encoding="utf-8")
    return page.evaluate(js)


def browser_fresh_F(page):
    """Capture a FRESH F from the browser by opening the invite dialog with a
    create-interception and reading the F token out of the minted body."""
    captured = {}

    def handle(route):
        req = route.request
        if req.method == "POST" and "invitations/create" in req.url:
            captured["body"] = req.post_data
            route.abort("blockedbyclient")
            return
        route.continue_()

    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(4000)
    page.route("**/invitation/brand/invitations/create", handle)
    try:
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)
        page.locator("input[placeholder*='email' i]").first.fill(EMAIL)
        page.wait_for_timeout(500)
        for name in ["Confirm and invite", "Invite", "Confirm"]:
            b = page.get_by_role("button", name=name)
            if b.count():
                b.first.click()
                break
        import time
        deadline = time.time() + 20
        while "body" not in captured and time.time() < deadline:
            page.wait_for_timeout(300)
    finally:
        page.unroute("**/invitation/brand/invitations/create", handle)
    body = json.loads(captured["body"])
    toks = {t["A"]: t["B"] for t in body["D"]["B"]}
    return toks["F"], toks["B"]  # fresh browser F and B from a real mint


def assess(ck, B, F):
    body = {
        "C": {"A?": "W", "B2": BRAND, "B3": [{"B8": {"B": EMAIL}, "B9": ROLE}], "B4": True},
        "G": {"B": [{"A": "B", "B": B}, {"A": "F", "B": F}],
              "F": "https://www.canva.com/settings/people"},
    }
    hdr = {"content-type": "application/json;charset=UTF-8", "x-canva-brand": BRAND,
           "x-canva-request": "assess", "x-canva-authz": ck.get("CAZ", ""),
           "x-canva-app": "home", "x-canva-locale": "en"}
    r = cffi.post(f"{BASE}/requestriskscoring/assess", data=json.dumps(body),
                  headers=hdr, cookies=ck, impersonate="chrome", timeout=30)
    t = r.text
    i = t.find("{")
    j = json.loads(t[i:]) if i >= 0 else {}
    # A:"B" == accepted (step B), A:"C" == denied
    return j.get("A"), ("RRS" if "security reasons" in t else "ok")


def main():
    p, ctx, page = L.connect()
    try:
        ck = L._cookies(ctx)
        bF, bB = browser_fresh_F(page)      # fresh browser F + B
        nB, nF = node("mint_b.js"), node("mint_f.js")

        out = {}
        out["browserB_browserF"] = assess(ck, bB, bF)
        out["browserB_nodeF"] = assess(ck, browser_mint_b(page), nF)
        out["nodeB_browserF"] = assess(ck, node("mint_b.js"), bF)
        out["nodeB_nodeF"] = assess(ck, node("mint_b.js"), node("mint_f.js"))
        print(json.dumps(out, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
