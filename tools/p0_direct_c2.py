"""P0 (a) retry: invite straight as Team brand designer in ONE request.

Role selector in the dialog is a button[role=combobox][aria-haspopup=listbox]
showing "Team member". Click it -> listbox opens -> pick "Team brand designer".
Then the browser mints a token block matching a role-C payload, so the HTTP
replay should be accepted as C with no separate update.

    run from tools/:  uv run python p0_direct_c2.py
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


def create_direct_c(page, ctx, email, timeout_s=25):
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

        # fill first email field
        email_inp = page.locator("input[placeholder*='email' i]").first
        email_inp.fill(email)
        page.wait_for_timeout(600)

        # open the role combobox (shows "Team member") and pick brand designer,
        # driven in-page to dodge overlay pointer-interception.
        picked = page.evaluate(
            """(label) => {
              const dlg = document.querySelector('[role=dialog]') || document.body;
              const combo = [...dlg.querySelectorAll('button[role=combobox][aria-haspopup=listbox]')]
                .find(b => /team member/i.test(b.textContent||''));
              if (!combo) return {step:'no-combo'};
              combo.click();
              return {step:'combo-clicked'};
            }""",
            "Team brand designer",
        )
        page.wait_for_timeout(700)
        # listbox now open somewhere in document; click the matching option
        opt = page.get_by_role("option", name="Team brand designer")
        if not opt.count():
            opt = page.get_by_role("menuitem", name="Team brand designer")
        clicked_opt = False
        if opt.count():
            opt.first.click()
            clicked_opt = True
        else:
            # fallback: click via JS by text among listbox options
            clicked_opt = page.evaluate(
                """(label) => {
                  const nodes = [...document.querySelectorAll('[role=option],[role=menuitem]')];
                  const t = nodes.find(n => (n.textContent||'').trim().toLowerCase() === label.toLowerCase())
                         || nodes.find(n => (n.textContent||'').toLowerCase().includes(label.toLowerCase()));
                  if (t) { t.click(); return true; }
                  return false;
                }""",
                "Team brand designer",
            )
        page.wait_for_timeout(600)

        # verify combobox now shows designer
        combo_state = page.evaluate(
            """() => {
              const dlg = document.querySelector('[role=dialog]') || document.body;
              const combo = [...dlg.querySelectorAll('button[role=combobox]')]
                .map(b => (b.textContent||'').trim()).slice(0,3);
              return combo;
            }"""
        )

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
        raise RuntimeError("create never fired; picked_opt=%s" % clicked_opt)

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
    return {
        "combo_after_pick": combo_state,
        "picked_option": clicked_opt,
        "minted_roles_in_payload": minted_roles,
        "http_status": r.status_code,
        "resp": r.text[:160],
    }


def main():
    p, ctx, page = L.connect()
    try:
        for _ in range(5):
            if role_of(BRAND, EMAIL, L._cookies(ctx)) is None:
                break
            L.delete(BRAND, EMAIL, L._cookies(ctx))
            time.sleep(2)
        res = create_direct_c(page, ctx, EMAIL)
        time.sleep(1)
        res["pending_role"] = role_of(BRAND, EMAIL, L._cookies(ctx))
        res["verdict"] = "DIRECT C OK (1 request)" if res["pending_role"] == "C" else "not C"
        print(json.dumps(res, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
