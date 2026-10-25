"""Canva brand-invite operations for the VHPS Canva service (P0 proven path).

Split by what each op needs:
  - create : browser mints the one-time anti-bot token block, we intercept +
             abort so the browser never spends it, then replay the exact body
             over plain HTTP (curl_cffi, Chrome TLS). Proven portable.
  - update : change an invitation's role. Plain HTTP, no token.
  - delete : cancel a pending invitation. Plain HTTP, no token.
  - pending: read pending invitations. Plain HTTP, no token.

Roles: "B" = Team member, "C" = Team brand designer.

The browser must already be logged in and parked on /settings/people, exposed
over CDP on PORT (see tools/p0_cdp_capture.py). Cookies are read live from that
browser so the session never drifts from what minted the token.
"""
import json
import time
from pathlib import Path

from curl_cffi import requests as cffi
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = 9333
BASE = "https://www.canva.com/_ajax"


def _people_page(ctx):
    for pg in ctx.pages:
        if "settings/people" in pg.url:
            return pg
    raise RuntimeError("no settings/people tab open over CDP")


def _cookies(ctx):
    return {c["name"]: c["value"] for c in ctx.cookies("https://www.canva.com")}


def _http(method, path, brand, cookies, *, canva_request, data=None, params=None):
    headers = {
        "x-canva-brand": brand,
        "x-canva-request": canva_request,
        "x-canva-authz": cookies.get("CAZ", ""),
    }
    if data is not None:
        headers["content-type"] = "application/json;charset=UTF-8"
    fn = cffi.post if method == "POST" else cffi.get
    kwargs = {"headers": headers, "cookies": cookies, "impersonate": "chrome", "timeout": 30}
    if data is not None:
        kwargs["data"] = data
    if params is not None:
        kwargs["params"] = params
    return fn(f"{BASE}/{path}", **kwargs)


def _unwrap(text):
    """Strip Canva's anti-hijack prefix (e.g. `)]}'...while(1);</x>//`)."""
    i = text.find("{")
    return json.loads(text[i:]) if i != -1 else None


# --- plain-HTTP ops (no browser token needed) ------------------------------

def pending(brand, cookies):
    r = _http(
        "GET", "invitation/v2/brand/invitations", brand, cookies,
        canva_request="findbrandinvitationsv2",
        params={"mode": "BY_BRAND", "projection": "C", "limit": "100",
                "brand": brand, "type": "B"},
    )
    data = _unwrap(r.text) or {}
    return [{"email": x.get("A"), "role": x.get("B"), "token": x.get("F")}
            for x in data.get("A", [])]


def delete(brand, email, cookies):
    r = _http(
        "POST", "invitation/brand/invitations/delete", brand, cookies,
        canva_request="deletebrandinvitations",
        data=json.dumps({"K": brand, "A?": "A", "A": [email]}),
    )
    return r.status_code


def update_role(brand, email, role, cookies):
    r = _http(
        "POST", "invitation/brand/invitations/update", brand, cookies,
        canva_request="updatebrandinvitations",
        data=json.dumps({"A": brand, "B": [{"A": email, "B": role}]}),
    )
    return r.status_code


# --- create: browser mints token, plain HTTP sends ------------------------

# Dialog label for each role code; selecting it before Confirm makes the
# browser mint a token block that matches a payload with that role.
_ROLE_LABEL = {"B": "Team member", "C": "Team brand designer"}


def create(page, ctx, brand, email, role="C", timeout_s=25):
    """Open the invite dialog, pick `role` in the dialog so the browser mints a
    token block matching that role, intercept+abort the create request, then
    replay its exact body over plain HTTP. One request — no separate role
    update. Returns (status_code, parsed_body)."""
    captured = {}
    role_label = _ROLE_LABEL.get(role)
    if role_label is None:
        raise ValueError(f"unknown role {role!r}; expected one of {sorted(_ROLE_LABEL)}")

    def handle(route):
        req = route.request
        if req.method == "POST" and "invitations/create" in req.url:
            captured["body"] = req.post_data
            captured["headers"] = dict(req.headers)
            route.abort("blockedbyclient")
            return
        route.continue_()

    # Start from a clean DOM so a leftover dialog/overlay can't eat the click.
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
        if field is None:
            raise RuntimeError("email field not found in invite dialog")
        field.fill(email)
        page.wait_for_timeout(600)

        # Pick the role in the dialog (default is "Team member"). The combobox
        # is a button[role=combobox][aria-haspopup=listbox]; click it in-page to
        # dodge overlay pointer-interception, then click the matching option.
        if role_label != "Team member":
            opened = page.evaluate(
                """() => {
                  const dlg = document.querySelector('[role=dialog]') || document.body;
                  const combo = [...dlg.querySelectorAll('button[role=combobox][aria-haspopup=listbox]')]
                    .find(b => /team member/i.test(b.textContent || ''));
                  if (!combo) return false;
                  combo.click();
                  return true;
                }"""
            )
            if not opened:
                raise RuntimeError("role combobox not found in invite dialog")
            page.wait_for_timeout(700)
            picked = page.evaluate(
                """(label) => {
                  const nodes = [...document.querySelectorAll('[role=option],[role=menuitem]')];
                  const t = nodes.find(n => (n.textContent || '').trim().toLowerCase() === label.toLowerCase())
                         || nodes.find(n => (n.textContent || '').toLowerCase().includes(label.toLowerCase()));
                  if (t) { t.click(); return true; }
                  return false;
                }""",
                role_label,
            )
            if not picked:
                raise RuntimeError(f"role option {role_label!r} not found in dropdown")
            page.wait_for_timeout(600)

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
        raise RuntimeError("create request never fired; dialog flow changed")

    # The minted token signs the payload, so the role in the body must already
    # be what we asked for — never patch it after minting (that triggers RRS).
    minted = json.loads(captured["body"])
    got = [e.get("B") for e in minted.get("A", [])]
    if any(g != role for g in got):
        raise RuntimeError(f"minted role {got} != requested {role!r}; aborting to avoid RRS")

    cookies = _cookies(ctx)
    hdr = captured["headers"]
    keep = ("content-type", "x-canva-brand", "x-canva-authz", "x-canva-request",
            "x-canva-app", "x-canva-locale", "x-canva-user", "x-canva-active-user",
            "x-canva-accept-prefix", "x-canva-analytics", "user-agent", "referer")
    send = {k: v for k, v in hdr.items() if k.lower() in keep}
    r = cffi.post(
        f"{BASE}/invitation/brand/invitations/create",
        data=captured["body"], headers=send, cookies=cookies,
        impersonate="chrome", timeout=30,
    )
    return r.status_code, _unwrap(r.text)


def connect():
    """Yield (p, ctx, page) for the live CDP browser. Caller closes `p`."""
    p = sync_playwright().start()
    b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
    ctx = b.contexts[0]
    return p, ctx, _people_page(ctx)
