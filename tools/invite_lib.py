"""Canva brand-invite operations for the VHPS Canva service.

Supports both:
  - Pure-Python headless HTTP flow (`assess_headless`, `create_headless`):
    Mints Castle.io (`B`, module 236954) and Canva Fingerprint (`F`, module 421141)
    tokens purely in Python (`castle_codec.py`), acquires a fresh reCAPTCHA
    Enterprise (`I`) token when not explicitly provided, and executes the 2-step
    `requestriskscoring/assess` -> `invitation/brand/invitations/create` flow
    over plain HTTP (`curl_cffi`, Chrome TLS impersonation).
  - Browser-assisted P0 flow (`create`): browser mints the anti-bot token block,
    intercept + abort so the browser never spends it, then replay over HTTP.
  - Plain-HTTP management ops (`pending`, `delete`, `update_role`): no token needed.

Roles: "B" = Team member, "C" = Team brand designer.
"""
import base64
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

from curl_cffi import requests as cffi
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from castle_codec import mint_castle_token, mint_f_token  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PORT = 9333
BASE = "https://www.canva.com/_ajax"
PEOPLE_URL = "https://www.canva.com/settings/people"
RECAPTCHA_SITEKEY = "6LcUC1UrAAAAAAe0KkS8Q6dXNa54krxFy0MEo3-v"
RECAPTCHA_ACTION = "CREATE_BRAND_INVITATIONS"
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


def _decode_cau_user_id(cau_value):
    """Extract the user ID (`A`) from Canva's Base64-encoded `CAU` cookie JSON."""
    if not cau_value:
        return None
    try:
        padded = cau_value + "=" * (-len(cau_value) % 4)
        obj = json.loads(base64.b64decode(padded).decode("utf-8"))
        if isinstance(obj, dict) and obj.get("A"):
            return str(obj["A"])
    except Exception:
        pass
    return cau_value


def _http(method, path, brand, cookies, *, canva_request, data=None, params=None):
    headers = {
        "x-canva-brand": brand,
        "x-canva-request": canva_request,
        "x-canva-authz": cookies.get("CAZ", ""),
        "x-canva-app": "home",
        "x-canva-locale": "en",
        "x-canva-accept-prefix": "no-prefix",
        "user-agent": DEFAULT_UA,
        "referer": PEOPLE_URL,
    }
    if cookies.get("CAU"):
        headers["x-canva-user"] = _decode_cau_user_id(cookies["CAU"])
        headers["x-canva-active-user"] = cookies["CAU"]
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


# --- pure-Python headless assess + create (cookies + curl_cffi) ------------

def _find_browser_exe():
    candidates = [
        os.environ.get("THORIUM_BIN", ""),
        r"C:\Users\taisa\AppData\Local\Thorium\Application\thorium.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for p in candidates:
        if p and Path(p).exists():
            return p
    return None


def mint_i_token_cdp(
    action=RECAPTCHA_ACTION,
    sitekey=RECAPTCHA_SITEKEY,
    *,
    port=PORT,
    auto_launch=True,
    profile_dir=None,
    timeout_s=15.0,
):
    """Mint a fresh reCAPTCHA Enterprise (`I`) token via CDP `grecaptcha.enterprise.execute`
    without touching the UI/DOM. If no CDP browser is listening on `port` and `auto_launch=True`,
    auto-starts Thorium/Chrome with `secrets/acc2_browser_profile` in the background.
    """
    js_expr = f"""async () => {{
        const deadline = Date.now() + 8000;
        while (Date.now() < deadline) {{
            if (window.grecaptcha && window.grecaptcha.enterprise && window.grecaptcha.enterprise.execute) {{
                return await window.grecaptcha.enterprise.execute('{sitekey}', {{action: '{action}'}});
            }}
            await new Promise(r => setTimeout(r, 150));
        }}
        throw new Error('grecaptcha.enterprise not ready on page');
    }}"""

    p = sync_playwright().start()
    try:
        try:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=2000)
        except Exception:
            if not auto_launch:
                return None
            exe = _find_browser_exe()
            if not exe:
                return None
            prof = Path(profile_dir) if profile_dir else (ROOT / "secrets" / "acc2_browser_profile")
            subprocess.Popen(
                [
                    exe,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={prof}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--window-position=-32000,-32000",
                    PEOPLE_URL,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + timeout_s
            browser = None
            while time.time() < deadline:
                try:
                    browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=1500)
                    break
                except Exception:
                    time.sleep(0.4)
            if browser is None:
                return None

        ctx = browser.contexts[0]
        page = None
        for pg in ctx.pages:
            if "canva.com" in pg.url:
                page = pg
                break
        if page is None:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(PEOPLE_URL, wait_until="domcontentloaded")

        # Wait until grecaptcha.enterprise is ready
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                tok = page.evaluate(js_expr)
                if tok:
                    return tok
            except Exception:
                time.sleep(0.5)
        return None
    finally:
        p.stop()


def build_assess_body(brand, email, role="C", *, b_token, f_token, i_token=None, page_url=PEOPLE_URL):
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


def build_create_body(brand, email, role="C", *, assess_id, b_token, f_token, page_url=PEOPLE_URL):
    """Build the `Tkb` (`SINGLE_USE_EMAILS`) JSON body for `POST /_ajax/invitation/brand/invitations/create`."""
    risk_ctx = {
        "B": [
            {"A": "B", "B": b_token},
            {"A": "F", "B": f_token},
        ],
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


def assess_headless(
    brand,
    email,
    cookies,
    *,
    role="C",
    i_token=None,
    init_ts_ms=None,
    b_token=None,
    f_token=None,
):
    """Run Step 1 (`POST /_ajax/requestriskscoring/assess`) in Python.

    Returns `(status_code, parsed_json, assess_id, init_ts_ms)`.
    When accepted by Canva RRS, `parsed_json.get("A") == "B"` and `assess_id == parsed_json.get("F")`.
    """
    cid = cookies.get("__cuid")
    now_ms = int(time.time() * 1000)
    use_init_ts = init_ts_ms if init_ts_ms is not None else (now_ms - 11050)

    use_i = i_token if i_token is not None else mint_i_token_cdp()
    b_tok = b_token or mint_castle_token(cid=cid, init_ts_ms=use_init_ts, mint_ts_ms=now_ms, warm=True)
    f_tok = f_token or mint_f_token(cid=cid, ts_ms=now_ms)
    body = build_assess_body(
        brand, email, role, b_token=b_tok, f_token=f_tok, i_token=use_i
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


def create_headless(brand, email, cookies, *, role="C", i_token=None):
    """Run the complete 2-step invite flow (`assess` -> `create`) in Python.

    Matches Canva's `PXS.dPj` / `D8p.CB` (modules 681408 / 669155):
      1. `g = [o4e(B2), Dmi(F1)]` starts concurrently right before `pHp` (`assess`),
         so `B1` (`assess`) and `B2` (`create`) share the exact same `init_ts_ms` and
         in-memory DOM/behavioral buffer (`rng` seed), with `mint_ts(B2) = mint_ts(B1) - 2ms`,
         and both requests carry the identical cached `F1` fingerprint string.
      2. Calls `POST /_ajax/requestriskscoring/assess` with `(B1, F1, I)` -> `assessId`.
      3. Calls `POST /_ajax/invitation/brand/invitations/create` with `(B2, F1, assessId)`.

    Returns `(status_code, parsed_body)`.
    """
    cid = cookies.get("__cuid")
    use_i = i_token if i_token is not None else mint_i_token_cdp()

    now_ms = int(time.time() * 1000)
    init_ts_ms = now_ms - 11050
    seed = random.randrange(1 << 30)

    # Shared cached F token (module 421141 caches the promise across assess & create)
    f_shared = mint_f_token(cid=cid, ts_ms=now_ms - 5, rng=random.Random(seed))
    # B2 (for create) is initiated ~2ms before B1 (for assess) on the same page state
    b2 = mint_castle_token(
        cid=cid, init_ts_ms=init_ts_ms, mint_ts_ms=now_ms - 2, warm=True, rng=random.Random(seed)
    )
    b1 = mint_castle_token(
        cid=cid, init_ts_ms=init_ts_ms, mint_ts_ms=now_ms, warm=True, rng=random.Random(seed)
    )

    a_status, a_body, assess_id, _ = assess_headless(
        brand,
        email,
        cookies,
        role=role,
        i_token=use_i,
        init_ts_ms=init_ts_ms,
        b_token=b1,
        f_token=f_shared,
    )
    if a_status != 200 or not assess_id:
        return a_status, {
            "error": "assess_rejected",
            "assess_status": a_status,
            "assess_response": a_body,
        }

    create_body = build_create_body(
        brand, email, role, assess_id=assess_id, b_token=b2, f_token=f_shared
    )
    r = _http(
        "POST",
        "invitation/brand/invitations/create",
        brand,
        cookies,
        canva_request="createbrandinvitations",
        data=json.dumps(create_body, separators=(",", ":")),
    )
    parsed = _unwrap(r.text) or {}
    if r.status_code != 200 or parsed.get("A?") != "A":
        return r.status_code, {
            "error": "create_rejected",
            "create_status": r.status_code,
            "create_response": parsed,
        }
    return r.status_code, parsed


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
