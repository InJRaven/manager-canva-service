"""Cleanest isolation: take the browser's REAL assess body (intercept+abort),
swap ONLY the B token with a pure-Python minted one (castle_codec.mint_castle_token),
keep F+I+payload identical, replay.

  pass (A:"B") -> Pure-Python minted B is a valid Castle token -> headless B viable.
  fail (A:"C") -> B rejected.

    run from tools/:  uv run python p0_swap_b.py
"""
import json
import subprocess
import time
from pathlib import Path

import invite_lib as L
from castle_codec import mint_castle_token
from curl_cffi import requests as cffi

ROOT = Path(__file__).resolve().parent.parent
VM_DIR = ROOT.parent / "vm_port"
BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
BASE = "https://www.canva.com/_ajax"


def python_b(ck=None):
    cid = (ck or {}).get("__cuid")
    return mint_castle_token(cid=cid, warm=True)


def node_b(ck=None):
    if not (VM_DIR / "mint_b_warm.js").exists():
        return python_b(ck)
    r = subprocess.run(["node", "mint_b_warm.js"], cwd=str(VM_DIR), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[:200])
    return r.stdout.strip()


def intercept_assess(page):
    captured = {}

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
    try:
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)
        page.locator("input[placeholder*='email' i]").first.fill(EMAIL)
        page.wait_for_timeout(600)
        for name in ["Confirm and invite", "Invite", "Confirm"]:
            b = page.get_by_role("button", name=name)
            if b.count():
                b.first.click()
                break
        deadline = time.time() + 20
        while "body" not in captured and time.time() < deadline:
            page.wait_for_timeout(300)
    finally:
        page.unroute("**/requestriskscoring/assess", handle)
    return captured


def replay(ck, headers, body_obj):
    keep = ("content-type", "x-canva-brand", "x-canva-authz", "x-canva-request",
            "x-canva-app", "x-canva-locale", "x-canva-user", "x-canva-active-user",
            "x-canva-accept-prefix", "x-canva-analytics", "user-agent", "referer")
    send = {k: v for k, v in headers.items() if k.lower() in keep}
    r = cffi.post(f"{BASE}/requestriskscoring/assess", data=json.dumps(body_obj),
                  headers=send, cookies=ck, impersonate="chrome", timeout=30)
    t = r.text
    i = t.find("{")
    j = json.loads(t[i:]) if i >= 0 else {}
    return j.get("A"), ("RRS" if "security reasons" in t else "ok")


def main():
    p, ctx, page = L.connect()
    try:
        cap = intercept_assess(page)
        if "body" not in cap:
            print(json.dumps({"err": "assess never fired"}))
            return
        ck = L._cookies(ctx)
        base = json.loads(cap["body"])

        out = {}
        # control: unmodified real body replay (should pass)
        out["control_unmodified"] = replay(ck, cap["headers"], json.loads(json.dumps(base)))

        # swap only B with pure-Python castle_codec.mint_castle_token()
        swapped_py = json.loads(json.dumps(base))
        blk_py = swapped_py.get("G") or swapped_py.get("D")
        for t in blk_py["B"]:
            if t["A"] == "B":
                t["B"] = python_b(ck)
        out["swap_B_python"] = replay(ck, cap["headers"], swapped_py)

        # swap only B with Node-minted if vm_port exists
        if (VM_DIR / "mint_b_warm.js").exists():
            swapped = json.loads(json.dumps(base))
            blk = swapped.get("G") or swapped.get("D")
            for t in blk["B"]:
                if t["A"] == "B":
                    t["B"] = node_b(ck)
            out["swap_B_node"] = replay(ck, cap["headers"], swapped)

        print(json.dumps(out, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
