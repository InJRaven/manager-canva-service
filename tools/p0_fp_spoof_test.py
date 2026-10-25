"""Decisive headless test: does the anti-bot VM need a REAL browser fingerprint,
or will a constant/fake one still mint an accepted token?

We stub canvas.toDataURL / getImageData, WebGL getParameter/getExtension, and
AudioContext in the live page BEFORE minting, then do a normal invite. If Canva
accepts (200, invitation issued) and the invite stays valid, the fingerprint is
cosmetic -> the VM can be ported to Node with faked signals (truly headless
create). If it 403/RRS, the fingerprint integrity is enforced -> a Node port
risks silent flagging/bans and browser mint stays mandatory.

    run from tools/:  uv run python p0_fp_spoof_test.py
"""
import json
import time

import invite_lib as L
from curl_cffi import requests as cffi

BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
BASE = "https://www.canva.com/_ajax"

SPOOF_JS = """() => {
  try {
    const C = HTMLCanvasElement.prototype;
    C.toDataURL = () => "data:image/png;base64,AAAACONSTANTCANVAS====";
    const g2d = CanvasRenderingContext2D.prototype;
    g2d.getImageData = function(x,y,w,h){ const a=new Uint8ClampedArray(w*h*4).fill(7); return new ImageData(a,w,h); };
    const patchGL = (P) => { if(!P) return;
      const gp = P.getParameter; P.getParameter = function(p){ return 1337; };
      P.getExtension = function(){ return null; };
      P.getSupportedExtensions = function(){ return []; };
    };
    patchGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
    patchGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);
    if (window.OfflineAudioContext) {
      const O = OfflineAudioContext.prototype;
      const sr = O.startRendering; O.startRendering = function(){ return Promise.reject(new Error("blocked")); };
    }
    return "spoofed";
  } catch (e) { return "spoof-err " + String(e); }
}"""


def role_of(cookies):
    for inv in L.pending(BRAND, cookies):
        if inv["email"] == EMAIL:
            return inv["role"]
    return None


def mint_and_send(page, ctx, email, role="C", timeout_s=25):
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
    spoof = page.evaluate(SPOOF_JS)  # patch AFTER load, BEFORE mint
    page.route("**/invitation/brand/invitations/create", handle)
    try:
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)
        page.locator("input[placeholder*='email' i]").first.fill(email)
        page.wait_for_timeout(600)
        if role == "C":
            page.evaluate("""() => {
              const dlg=document.querySelector('[role=dialog]')||document.body;
              const c=[...dlg.querySelectorAll('button[role=combobox][aria-haspopup=listbox]')].find(b=>/team member/i.test(b.textContent||''));
              if(c) c.click();
            }""")
            page.wait_for_timeout(700)
            page.evaluate("""(label)=>{
              const n=[...document.querySelectorAll('[role=option],[role=menuitem]')];
              const t=n.find(x=>(x.textContent||'').toLowerCase().includes(label.toLowerCase()));
              if(t) t.click();
            }""", "Team brand designer")
            page.wait_for_timeout(600)
        for name in ["Confirm and invite", "Invite", "Confirm"]:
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
        return {"spoof": spoof, "err": "create never fired"}

    cookies = L._cookies(ctx)
    hdr = captured["headers"]
    keep = ("content-type", "x-canva-brand", "x-canva-authz", "x-canva-request",
            "x-canva-app", "x-canva-locale", "x-canva-user", "x-canva-active-user",
            "x-canva-accept-prefix", "x-canva-analytics", "user-agent", "referer")
    send = {k: v for k, v in hdr.items() if k.lower() in keep}
    r = cffi.post(f"{BASE}/invitation/brand/invitations/create",
                  data=captured["body"], headers=send, cookies=cookies,
                  impersonate="chrome", timeout=30)
    ok = r.status_code == 200 and "RRS" not in r.text and '"M"' in r.text
    return {"spoof": spoof, "http_status": r.status_code, "accepted": ok,
            "resp": r.text[:140]}


def main():
    p, ctx, page = L.connect()
    try:
        for _ in range(5):
            if role_of(L._cookies(ctx)) is None:
                break
            L.delete(BRAND, EMAIL, L._cookies(ctx))
            time.sleep(2)
        res = mint_and_send(page, ctx, EMAIL, role="C")
        time.sleep(2)
        res["pending_after"] = role_of(L._cookies(ctx))
        # cleanup
        L.delete(BRAND, EMAIL, L._cookies(ctx))
        res["verdict"] = ("FINGERPRINT COSMETIC -> Node port viable"
                          if res.get("accepted") and res.get("pending_after") == "C"
                          else "FINGERPRINT ENFORCED -> browser mint required")
        print(json.dumps(res, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
