"""Canva brand-invite operations for the VHPS Canva service.

Supports both:
  - Pure-Python headless HTTP flow (`assess_headless`, `create_headless`):
    Mints Castle.io (`B`, module 236954), Google reCAPTCHA Enterprise (`I`),
    and Canva Fingerprint (`F`, module 421141) tokens purely in Python and
    executes the `invitation/brand/invitations/create` flow over plain HTTP
    (`curl_cffi`, Chrome TLS impersonation) using only cookies.
  - Browser-assisted P0 flow (`create`): browser mints the anti-bot token block,
    intercept + abort so the browser never spends it, then replay over HTTP.
  - Plain-HTTP management ops (`brand_info`, `members`, `pending`, `delete`, `update_role`).

Roles: "B" = Team member, "C" = Team brand designer.
"""
import json
import re
import sys
import time
from pathlib import Path

from curl_cffi import requests as cffi

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional for pure-HTTP headless mode
    sync_playwright = None  # type: ignore[assignment]

sys.path.insert(0, str(Path(__file__).resolve().parent))
from castle_codec import mint_castle_token, mint_f_token  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PORT = 9333
BASE = "https://www.canva.com/_ajax"
PEOPLE_URL = "https://www.canva.com/settings/people"
RECAPTCHA_SITEKEY = "6LcUC1UrAAAAAAe0KkS8Q6dXNa54krxFy0MEo3-v"
RECAPTCHA_ORIGIN_CO = "aHR0cHM6Ly93d3cuY2FudmEuY29tOjQ0Mw.."
RECAPTCHA_V = "bSuJ2xBC8cHT21-c68JXN31m"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)


def _people_page(ctx):
    for pg in ctx.pages:
        if "settings/people" in pg.url:
            return pg
    raise RuntimeError("no settings/people tab open over CDP")


def _cookies(ctx):
    return {c["name"]: c["value"] for c in ctx.cookies("https://www.canva.com")}


def _extract_canva_user_id(cookies):
    """Extract the `UA...` user ID from the base64-encoded `CAU` cookie if present."""
    cau = cookies.get("CAU", "")
    if not cau:
        return None
    if cau.startswith("UA"):
        return cau
    try:
        import base64
        padded = cau + "=" * (-len(cau) % 4)
        obj = json.loads(base64.urlsafe_b64decode(padded))
        if isinstance(obj, dict) and isinstance(obj.get("A"), str):
            return obj["A"]
    except Exception:
        pass
    return None


def _http(method, path, brand, cookies, *, canva_request, data=None, params=None):
    headers = {
        "x-canva-brand": brand,
        "x-canva-request": canva_request,
        "x-canva-authz": cookies.get("CAZ", ""),
        "x-canva-app": "home",
        "x-canva-locale": "en",
        "user-agent": DEFAULT_UA,
        "referer": PEOPLE_URL,
    }
    uid = _extract_canva_user_id(cookies)
    if uid:
        headers["x-canva-user"] = uid
        headers["x-canva-active-user"] = uid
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

def brand_info(brand, cookies):
    """Fetch brand metadata (`displayName`, `maxCapacity` in `settings.R`, `memberCount`) via `GET /_ajax/profile/brands/{brand}`."""
    r = _http(
        "GET", f"profile/brands/{brand}", brand, cookies,
        canva_request="getbrandapi",
        params=[("v2", "true"), ("projection", "SETTINGS_2"), ("projection", "MEMBER_COUNT")],
    )
    data = _unwrap(r.text) or {}
    b = data.get("brand") or {}
    settings = b.get("settings") or {}
    return {
        "brand_id": b.get("id") or brand,
        "display_name": b.get("displayName"),
        "max_capacity": settings.get("R"),
        "member_count": b.get("memberCount"),
    }


def members(brand, cookies):
    """Fetch all active members of `brand` via `GET /_ajax/profile/v2/brands/{brand}/members`."""
    all_members = []
    continuation = None
    for _ in range(20):
        params = {"type": "ALL", "includeEmails": "true", "limit": "100"}
        if continuation:
            params["continuation"] = continuation
        r = _http(
            "GET", f"profile/v2/brands/{brand}/members", brand, cookies,
            canva_request="findbrandmembersv2",
            params=params,
        )
        data = _unwrap(r.text) or {}
        for m in data.get("members", []):
            user = m.get("user") or {}
            email = m.get("email") or user.get("email")
            all_members.append({
                "email": email,
                "role": m.get("role"),
                "user_id": user.get("id"),
                "display_name": user.get("displayName"),
            })
        continuation = data.get("continuation")
        if not continuation:
            break
    return all_members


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


# --- pure-Python headless assess + create (cookies + curl_cffi only) -------

def mint_i_token(
    sitekey: str = RECAPTCHA_SITEKEY,
    action: str = "CREATE_BRAND_INVITATIONS",
) -> str | None:
    """Mint a Google reCAPTCHA Enterprise (`I`) token for Canva RRS over plain HTTP."""
    import urllib.parse

    v = RECAPTCHA_V
    try:
        js_r = cffi.get(
            f"https://www.google.com/recaptcha/enterprise.js?render={sitekey}",
            impersonate="chrome",
            timeout=15,
        )
        m_v = re.search(r"releases/([^/]+)/", js_r.text)
        if m_v:
            v = m_v.group(1)
    except Exception:
        pass

    anchor_url = (
        f"https://www.google.com/recaptcha/enterprise/anchor"
        f"?ar=1&k={sitekey}&co={RECAPTCHA_ORIGIN_CO}&hl=en&v={v}&size=invisible"
    )
    r_anchor = cffi.get(
        anchor_url,
        headers={"referer": "https://www.canva.com/"},
        impersonate="chrome",
        timeout=15,
    )
    m = re.search(r'id="recaptcha-token"\s+value="([^"]+)"', r_anchor.text)
    if not m:
        return None
    c_tok = m.group(1)

    reload_url = f"https://www.google.com/recaptcha/enterprise/reload?k={sitekey}"
    form_data = urllib.parse.urlencode(
        {
            "v": v,
            "reason": "q",
            "c": c_tok,
            "k": sitekey,
            "co": RECAPTCHA_ORIGIN_CO,
            "hl": "en",
            "size": "invisible",
            "sa": action,
        }
    )
    r_reload = cffi.post(
        reload_url,
        data=form_data,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "referer": anchor_url,
        },
        impersonate="chrome",
        timeout=15,
    )
    m_rresp = re.search(r'\["rresp","([^"]+)"', r_reload.text)
    return m_rresp.group(1) if m_rresp else None


def build_assess_body(brand, email, role="B", *, b_token, f_token, i_token=None, page_url=PEOPLE_URL):
    """Build the `oYa` JSON body for `POST /_ajax/requestriskscoring/assess`."""
    tokens = [
        {"A": "B", "B": b_token},
        {"A": "F", "B": f_token},
    ]
    if i_token:
        tokens.append({"A": "I", "B": i_token})
    return {
        "C": {
            "A?": "W",
            "B2": brand,
            "B3": [{"B8": {"B": email}, "B9": role}],
            "B4": True,
        },
        "G": {
            "B": tokens,
            "F": page_url,
        },
    }


def build_create_body(
    brand,
    email,
    role="B",
    *,
    assess_id=None,
    b_token,
    f_token,
    i_token=None,
    page_url=PEOPLE_URL,
):
    """Build the `Tkb` (`SINGLE_USE_EMAILS`) JSON body for `POST /_ajax/invitation/brand/invitations/create`."""
    tokens = [{"A": "B", "B": b_token}]
    if i_token:
        tokens.append({"A": "I", "B": i_token})
    tokens.append({"A": "F", "B": f_token})
    risk_ctx = {
        "B": tokens,
        "F": page_url,
    }
    if assess_id:
        risk_ctx["G"] = assess_id
    return {
        "K": brand,
        "A?": "A",
        "A": [{"A": email, "B": role}],
        "B": True,
        "D": risk_ctx,
    }


def assess_headless(brand, email, cookies, *, role="B", i_token=None, init_ts_ms=None):
    """Run Step 1 (`POST /_ajax/requestriskscoring/assess`) purely in Python without a browser.

    Returns `(status_code, parsed_json, assess_id, init_ts_ms)`.
    When accepted by Canva RRS, `parsed_json.get("A") == "B"` and `assess_id == parsed_json.get("F")`.
    """
    cid = cookies.get("__cuid")
    now_ms = int(time.time() * 1000)
    use_init_ts = init_ts_ms if init_ts_ms is not None else (now_ms - 7800)

    b_tok = mint_castle_token(cid=cid, init_ts_ms=use_init_ts, mint_ts_ms=now_ms, warm=True)
    f_tok = mint_f_token(cid=cid, ts_ms=now_ms)
    body = build_assess_body(
        brand, email, role, b_token=b_tok, f_token=f_tok, i_token=i_token
    )
    r = _http(
        "POST",
        "requestriskscoring/assess",
        brand,
        cookies,
        canva_request="assess",
        data=json.dumps(body, separators=(",", ":")),
    )
    parsed = _unwrap(r.text) or {}
    assess_id = parsed.get("F") if parsed.get("A") == "B" else None
    return r.status_code, parsed, assess_id, use_init_ts


def create_headless(brand, email, cookies, *, role="B", i_token=None):
    """Run the pure-Python invite flow using only cookies.

    Per Canva's `requestriskscoring/config/actions` (`CREATE_BRAND_INVITATIONS` has
    `E5t = false` and requires tool tokens `B`, `I`, and `F`), we mint:
      - `B`: Castle.io token (`mint_castle_token`)
      - `I`: Google reCAPTCHA Enterprise token (`mint_i_token`)
      - `F`: Canva Fingerprint v3 token (`mint_f_token`)
    and send them directly to `POST /_ajax/invitation/brand/invitations/create`.

    Returns `(status_code, parsed_body)`.
    """
    use_i_tok = i_token or mint_i_token(action="CREATE_BRAND_INVITATIONS")
    if not use_i_tok:
        return 503, {"error": "recaptcha_mint_failed"}

    cid = cookies.get("__cuid")
    now_ms = int(time.time() * 1000)
    init_ts_ms = now_ms - 7800
    b_tok = mint_castle_token(cid=cid, init_ts_ms=init_ts_ms, mint_ts_ms=now_ms, warm=True)
    f_tok = mint_f_token(cid=cid, ts_ms=now_ms)
    create_body = build_create_body(
        brand,
        email,
        role,
        assess_id=None,
        b_token=b_tok,
        f_token=f_tok,
        i_token=use_i_tok,
    )
    r = _http(
        "POST",
        "invitation/brand/invitations/create",
        brand,
        cookies,
        canva_request="createbrandinvitations",
        data=json.dumps(create_body, separators=(",", ":")),
    )
    parsed = _unwrap(r.text)
    if r.status_code != 200 or not isinstance(parsed, dict) or not isinstance(parsed.get("A"), list):
        return r.status_code, {
            "error": (parsed.get("code") or parsed.get("message") or "create_rejected")
            if isinstance(parsed, dict)
            else f"http_{r.status_code}",
            "create_status": r.status_code,
            "create_response": parsed,
        }
    return r.status_code, parsed


# --- create: browser mints token, plain HTTP sends ------------------------

# Dialog label for each role code; selecting it before Confirm makes the
# browser mint a token block that matches a payload with that role.
_ROLE_LABEL = {"B": "Team member", "C": "Team brand designer"}


def create(page, ctx, brand, email, role="B", timeout_s=25):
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
