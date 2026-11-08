"""Canva brand-invite operations for the VHPS Canva service.

Supports both:
  - Pure-Python headless HTTP flow (`assess_headless`, `create_headless`):
    Mints Castle.io (`B`, module 236954) and Canva Fingerprint (`F`, module 421141)
    tokens purely in Python (`castle_codec.py`), acquires a fresh reCAPTCHA
    Enterprise (`I`) token (from a remote HTTP I-Token Microservice `CANVA_I_TOKEN_URL`
    so worker machines need zero browser installed, or via an unauthenticated
    background browser tab locally), and executes the 2-step
    `requestriskscoring/assess` -> `invitation/brand/invitations/create` flow
    over plain HTTP (`curl_cffi`, Chrome TLS impersonation).
  - Browser-assisted P0 flow (`create`): browser mints the anti-bot token block,
    intercept + abort so the browser never spends it, then replay over HTTP.
  - Plain-HTTP management ops (`brand_info`, `members`, `membership_events`,
    `member_join_dates`, `pending`, `delete`, `update_role`).

Roles: "B" = Team member, "C" = Team brand designer.
"""
import asyncio
import base64
import concurrent.futures
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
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
LOGIN_URL = "https://www.canva.com/login"
RECAPTCHA_SITEKEY = "6LcUC1UrAAAAAAe0KkS8Q6dXNa54krxFy0MEo3-v"
RECAPTCHA_ACTION = "CREATE_BRAND_INVITATIONS"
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


def _decode_cau_user_id(cau_value):
    """Extract the user ID (`A`) from Canva's Base64-encoded `CAU` cookie JSON."""
    if not cau_value:
        return None
    if cau_value.startswith("UA"):
        return cau_value
    try:
        padded = cau_value + "=" * (-len(cau_value) % 4)
        obj = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("A"), str):
            return obj["A"]
    except Exception:
        pass
    return cau_value


def _extract_canva_user_id(cookies):
    """Extract the `UA...` user ID from the base64-encoded `CAU` cookie if present."""
    return _decode_cau_user_id(cookies.get("CAU", ""))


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


def _epoch_ms_to_iso(val):
    """Convert an epoch-milliseconds timestamp (`changeDate` / `creationDate`) to UTC ISO-8601."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and ("-" in val or "T" in val):
        return val
    try:
        ms = int(val)
        if ms <= 0:
            return None
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()
    except (ValueError, TypeError, OSError):
        return None


# --- plain-HTTP ops (no browser token needed) ------------------------------

def brand_info(brand, cookies):
    """Fetch brand metadata (`displayName`, `maxCapacity` in `settings.R`, `memberCount`, `creationDate`) via `GET /_ajax/profile/brands/{brand}`."""
    r = _http(
        "GET", f"profile/brands/{brand}", brand, cookies,
        canva_request="getbrandapi",
        params=[("v2", "true"), ("projection", "SETTINGS_2"), ("projection", "MEMBER_COUNT")],
    )
    data = _unwrap(r.text) or {}
    b = data.get("brand") or data.get("A") or {}
    settings = b.get("settings") or {}
    creation_raw = b.get("creationDate") if b.get("creationDate") is not None else b.get("B")
    return {
        "brand_id": b.get("id") or b.get("A") or brand,
        "display_name": b.get("displayName") or b.get("D"),
        "max_capacity": settings.get("R"),
        "member_count": b.get("memberCount"),
        "creation_date": _epoch_ms_to_iso(creation_raw),
    }


_EVENT_TYPE_MAP = {
    "ADD": "ADD",
    "B": "ADD",
    1: "ADD",
    "REMOVE": "REMOVE",
    "C": "REMOVE",
    2: "REMOVE",
    "LOCK": "LOCK",
    "D": "LOCK",
    3: "LOCK",
    "UNLOCK": "UNLOCK",
    "E": "UNLOCK",
    4: "UNLOCK",
}


_EVENTS_FORBIDDEN_BRANDS: set[str] = set()


def _parse_membership_event_items(raw_events, default_brand):
    parsed = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        ev_user = ev.get("user") or ev.get("B")
        raw_type = ev.get("type") if ev.get("type") is not None else ev.get("C")
        norm_type = _EVENT_TYPE_MAP.get(raw_type, str(raw_type or ""))
        change_ms = ev.get("changeDate") if ev.get("changeDate") is not None else ev.get("D")
        ev_id = ev.get("id") if ev.get("id") is not None else ev.get("E")
        try:
            change_ms_int = int(change_ms) if change_ms is not None else None
        except (ValueError, TypeError):
            change_ms_int = None
        try:
            ev_id_int = int(ev_id) if ev_id is not None else 0
        except (ValueError, TypeError):
            ev_id_int = 0
        parsed.append({
            "id": ev_id_int,
            "brand": ev.get("brand") or ev.get("A") or default_brand,
            "user_id": ev_user,
            "type": norm_type,
            "change_date_ms": change_ms_int,
            "joined_at": _epoch_ms_to_iso(change_ms_int if change_ms_int is not None else change_ms),
        })
    return parsed


def _self_membership_events(brand, cookies):
    """Fetch membership events for the logged-in user (`?user={self_uid}`, without `brand` param).

    On standard Canva Pro teams, `GET /_ajax/profile/memberships/events?brand=...` returns 403,
    whereas `GET /_ajax/profile/memberships/events?user={self_uid}&limit=100` returns 200 OK
    with all `ADD` / `REMOVE` events of the authenticated user across brands.
    """
    self_uid = _extract_canva_user_id(cookies)
    if not self_uid:
        return []
    r = _http(
        "GET",
        "profile/memberships/events",
        brand,
        cookies,
        canva_request="findbrandmembershipevents",
        params={"user": self_uid, "limit": "100"},
    )
    if getattr(r, "status_code", 200) != 200:
        return []
    data = _unwrap(r.text) or {}
    raw_events = (
        data.get("events")
        if isinstance(data.get("events"), list)
        else (data.get("A") if isinstance(data.get("A"), list) else [])
    )
    all_evs = _parse_membership_event_items(raw_events, brand)
    return [ev for ev in all_evs if ev.get("brand") == brand]


def brand_user_report_dates(brand, cookies, *, max_pages=10):
    """Fetch per-member LAST-ACTIVE timestamps (`E` / `Pbk`) from
    `GET /_ajax/brandreport/v2/branduserreport` (`canva_request="getuserreportv2"`).

    This is when the member last used Canva in the team, NOT when they joined it,
    so it must never be used as `joined_at` (it moves forward every time the
    member edits a design).
    """
    end_ms = (int(time.time()) // 86400) * 86400000
    start_ms = end_ms - 30 * 86400000
    try:
        r_min = _http(
            "GET",
            "brandreport/v2/minimumdate",
            brand,
            cookies,
            canva_request="getminimumdatev2",
            params={"brand": brand},
        )
        if getattr(r_min, "status_code", 200) == 200:
            min_data = _unwrap(r_min.text) or {}
            cand = min_data.get("B") or min_data.get("QEq")
            if isinstance(cand, int) and 0 < cand <= end_ms:
                start_ms = cand
    except Exception:
        pass

    result = {}
    continuation = None
    for _ in range(max_pages):
        params = {
            "brandId": brand,
            "startTimestamp": str(start_ms),
            "endTimestamp": str(end_ms),
            "orderDirection": "B",
            "orderBy": "B",
            "limit": "100",
        }
        if continuation:
            params["continuation"] = continuation
        r = _http(
            "GET",
            "brandreport/v2/branduserreport",
            brand,
            cookies,
            canva_request="getuserreportv2",
            params=params,
        )
        if getattr(r, "status_code", 200) != 200:
            break
        data = _unwrap(r.text) or {}
        rows = (
            data.get("A")
            if isinstance(data.get("A"), list)
            else (data.get("X5r") if isinstance(data.get("X5r"), list) else [])
        )
        for row in rows:
            if not isinstance(row, dict):
                continue
            uid = row.get("A") or row.get("userId")
            ts_ms = row.get("E") if row.get("E") is not None else row.get("Pbk")
            iso_val = _epoch_ms_to_iso(ts_ms)
            if uid and iso_val:
                result[uid] = iso_val
        continuation = data.get("B") or data.get("continuation")
        if not continuation:
            break
    return result


def membership_events(brand, cookies, *, user_id=None, max_pages=20):
    """Fetch historical brand membership change events (`IOb` / `__c.fvu`) via
    `GET /_ajax/profile/memberships/events` (`canva_request="findbrandmembershipevents"`).
    """
    if brand in _EVENTS_FORBIDDEN_BRANDS:
        return []
    events = []
    continuation = None
    for _ in range(max_pages):
        params = {"brand": brand, "limit": "100"}
        if user_id:
            params["user"] = user_id
        if continuation:
            params["continuation"] = continuation
        r = _http(
            "GET",
            "profile/memberships/events",
            brand,
            cookies,
            canva_request="findbrandmembershipevents",
            params=params,
        )
        sc = getattr(r, "status_code", 200)
        if sc in (401, 403, 404):
            _EVENTS_FORBIDDEN_BRANDS.add(brand)
            break
        if sc != 200:
            break
        data = _unwrap(r.text) or {}
        raw_events = (
            data.get("events")
            if isinstance(data.get("events"), list)
            else (data.get("A") if isinstance(data.get("A"), list) else [])
        )
        events.extend(_parse_membership_event_items(raw_events, brand))
        continuation = data.get("continuation") or data.get("B")
        if not continuation:
            break
    return events


def member_join_dates(brand, cookies, *, members_list=None):
    """Resolve `{user_id: joined_at_iso}` for brand members from real ADD events
    (`findbrandmembershipevents`). On Canva Pro teams where the brand-wide call returns 403,
    only the logged-in account's own events are available; other members get no date here
    (the caller keeps the date it first saw them instead of guessing).
    """
    best_by_user = {}  # user_id -> (change_date_ms, ev_id, joined_at_iso)

    def _ingest(ev_list):
        for ev in ev_list:
            if ev.get("type") != "ADD":
                continue
            uid = ev.get("user_id")
            iso_val = ev.get("joined_at")
            if not uid or not iso_val:
                continue
            ms = ev.get("change_date_ms") or 0
            eid = ev.get("id") or 0
            prev = best_by_user.get(uid)
            if prev is None or (ms, eid) >= (prev[0], prev[1]):
                best_by_user[uid] = (ms, eid, iso_val)

    brand_evs = membership_events(brand, cookies)
    _ingest(brand_evs)

    if members_list and brand not in _EVENTS_FORBIDDEN_BRANDS and brand_evs:
        missing_uids = [
            m.get("user_id")
            for m in members_list
            if isinstance(m, dict) and m.get("user_id") and m.get("user_id") not in best_by_user
        ]
        if len(missing_uids) <= 3:
            for uid in missing_uids:
                if brand in _EVENTS_FORBIDDEN_BRANDS:
                    break
                _ingest(membership_events(brand, cookies, user_id=uid, max_pages=2))

    if brand in _EVENTS_FORBIDDEN_BRANDS:
        try:
            _ingest(_self_membership_events(brand, cookies))
        except Exception:
            pass

    return {uid: val[2] for uid, val in best_by_user.items()}


def members(brand, cookies, *, include_join_dates=True):
    """Fetch all active members of `brand` via `GET /_ajax/profile/v2/brands/{brand}/members`
    and enrich each member with historical `joined_at` from `findbrandmembershipevents`.
    """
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
        raw_members = (
            data.get("members")
            if isinstance(data.get("members"), list)
            else (data.get("A") if isinstance(data.get("A"), list) else [])
        )
        for m in raw_members:
            user = m.get("user") or m.get("A") or {}
            email = m.get("email") or m.get("B") or user.get("email") or user.get("K")
            all_members.append({
                "email": email,
                "role": m.get("role") or m.get("D"),
                "user_id": user.get("id") or user.get("A"),
                "display_name": user.get("displayName") or user.get("D"),
                "joined_at": _epoch_ms_to_iso(m.get("joined_at")),
            })
        continuation = data.get("continuation") or data.get("B")
        if not continuation:
            break

    if include_join_dates and all_members:
        try:
            join_map = member_join_dates(brand, cookies, members_list=all_members)
        except Exception:
            join_map = {}
        for m in all_members:
            uid = m.get("user_id")
            if uid and uid in join_map and not m.get("joined_at"):
                m["joined_at"] = join_map[uid]
        # Pro teams (brand events 403): the activity report gives "last active",
        # shown separately; it is not a join date.
        if brand in _EVENTS_FORBIDDEN_BRANDS:
            try:
                active_map = brand_user_report_dates(brand, cookies)
            except Exception:
                active_map = {}
            for m in all_members:
                uid = m.get("user_id")
                if uid and active_map.get(uid):
                    m["last_active_at"] = active_map[uid]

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


def remove_member(brand, cookies, *, user_id=None, email=None):
    """Remove an existing member from `brand` via `POST /_ajax/profile/brands/members`
    (`canva_request="updatebrandmembers"`, protobuf schema `__c.Ylw`).
    """
    target_uid = (user_id or "").strip()
    if not target_uid and email:
        norm_email = email.strip().lower()
        for m in members(brand, cookies, include_join_dates=False):
            if (m.get("email") or "").strip().lower() == norm_email and m.get("user_id"):
                target_uid = str(m["user_id"]).strip()
                break
    if not target_uid:
        return 404, {"error": "member_not_found"}

    payload = {
        "brand": brand,
        "remove": [target_uid],
    }
    r = _http(
        "POST",
        "profile/brands/members",
        brand,
        cookies,
        canva_request="updatebrandmembers",
        data=json.dumps(payload, separators=(",", ":")),
    )
    parsed = _unwrap(r.text) or {}
    return r.status_code, parsed


# --- I-token acquisition (Remote HTTP Microservice OR Unauthenticated CDP) --

def _find_browser_exe():
    """Find any Chromium-based browser installed on any Windows/Linux/macOS machine."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    candidates = [
        os.environ.get("THORIUM_BIN", ""),
        os.environ.get("CHROME_BIN", ""),
        str(Path(local_app) / "Thorium" / "Application" / "thorium.exe") if local_app else "",
        str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else "",
        str(Path(prog_files) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(prog_files) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"),
        str(Path(prog_files) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for p in candidates:
        if p and Path(p).exists():
            return p
    return None


def fetch_i_token_remote(
    url,
    *,
    action=RECAPTCHA_ACTION,
    sitekey=RECAPTCHA_SITEKEY,
    api_key=None,
    timeout_s=15.0,
):
    """Fetch a fresh reCAPTCHA Enterprise ('I') token over pure HTTP from `i_token_server.py`
    (so client/worker machines need zero browser or Playwright installed).
    """
    use_key = api_key if api_key is not None else os.environ.get("I_TOKEN_API_KEY", "")
    headers = {"Accept": "application/json"}
    if use_key:
        headers["X-Api-Key"] = use_key
    r = cffi.get(
        url,
        params={"action": action, "sitekey": sitekey},
        headers=headers,
        timeout=timeout_s,
    )
    if r.status_code == 200:
        data = r.json()
        if isinstance(data, dict) and data.get("i_token"):
            return data["i_token"]
    return None


def _mint_i_token_cdp_sync(
    action=RECAPTCHA_ACTION,
    sitekey=RECAPTCHA_SITEKEY,
    *,
    port=PORT,
    auto_launch=True,
    profile_dir=None,
    timeout_s=15.0,
):
    if sync_playwright is None:
        return None

    js_expr = """async ({sitekey, action}) => {
        if (!window.grecaptcha || !window.grecaptcha.enterprise) {
            await new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = `https://www.google.com/recaptcha/enterprise.js?render=${sitekey}`;
                s.onload = resolve;
                s.onerror = reject;
                document.head.appendChild(s);
            });
        }
        const deadline = Date.now() + 8000;
        while (Date.now() < deadline) {
            if (window.grecaptcha && window.grecaptcha.enterprise && window.grecaptcha.enterprise.execute) {
                return await new Promise((resolve, reject) => {
                    window.grecaptcha.enterprise.ready(() => {
                        window.grecaptcha.enterprise.execute(sitekey, {action})
                            .then(resolve).catch(reject);
                    });
                });
            }
            await new Promise(r => setTimeout(r, 120));
        }
        throw new Error('grecaptcha.enterprise not ready on page');
    }"""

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
            default_prof = ROOT / "secrets" / "acc2_browser_profile"
            if profile_dir:
                prof = Path(profile_dir)
            elif default_prof.exists():
                prof = default_prof
            else:
                prof = Path(tempfile.gettempdir()) / f"canva_itok_profile_{port}"
                prof.mkdir(parents=True, exist_ok=True)
            cmd = [
                exe,
                f"--remote-debugging-port={port}",
                "--remote-allow-origins=*",
                f"--user-data-dir={prof}",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-position=-32000,-32000",
            ]
            if os.name != "nt":
                cmd.extend(["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            cmd.append(LOGIN_URL)
            subprocess.Popen(
                cmd,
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
            page.goto(LOGIN_URL, wait_until="domcontentloaded")

        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                tok = page.evaluate(js_expr, {"sitekey": sitekey, "action": action})
                if tok:
                    return tok
            except Exception:
                time.sleep(0.5)
        return None
    finally:
        p.stop()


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
    without touching the UI/DOM. Safe to call from both synchronous code and inside an
    active `asyncio` event loop (such as FastAPI `async def` routes).
    """
    if sync_playwright is None:
        return None
    try:
        asyncio.get_running_loop()
        in_async_loop = True
    except RuntimeError:
        in_async_loop = False

    if in_async_loop:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                _mint_i_token_cdp_sync,
                action,
                sitekey,
                port=port,
                auto_launch=auto_launch,
                profile_dir=profile_dir,
                timeout_s=timeout_s,
            )
            return fut.result(timeout=timeout_s + 10.0)

    return _mint_i_token_cdp_sync(
        action,
        sitekey,
        port=port,
        auto_launch=auto_launch,
        profile_dir=profile_dir,
        timeout_s=timeout_s,
    )


def acquire_i_token(
    *,
    i_token=None,
    i_token_url=None,
    action=RECAPTCHA_ACTION,
    sitekey=RECAPTCHA_SITEKEY,
):
    """Resolve an 'I' token using:
      1. Explicit `i_token` string if passed.
      2. Remote I-Token HTTP Microservice (`i_token_url` or env `CANVA_I_TOKEN_URL`) — 100% browserless on worker.
      3. Local unauthenticated background CDP browser (`mint_i_token_cdp`).
    """
    if i_token:
        return i_token
    remote_url = i_token_url or os.environ.get("CANVA_I_TOKEN_URL", "").strip()
    if remote_url:
        tok = fetch_i_token_remote(remote_url, action=action, sitekey=sitekey)
        if tok:
            return tok
    return mint_i_token_cdp(action=action, sitekey=sitekey)


# --- pure-Python headless assess + create (cookies + curl_cffi) ------------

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


def build_create_body(
    brand,
    email,
    role="C",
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


def assess_headless(
    brand,
    email,
    cookies,
    *,
    role="C",
    i_token=None,
    i_token_url=None,
    init_ts_ms=None,
    b_token=None,
    f_token=None,
):
    """Run Step 1 (`POST /_ajax/requestriskscoring/assess`) in Python."""
    cid = cookies.get("__cuid")
    now_ms = int(time.time() * 1000)
    use_init_ts = init_ts_ms if init_ts_ms is not None else (now_ms - 11050)

    use_i = acquire_i_token(i_token=i_token, i_token_url=i_token_url)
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


# Verdict of `requestriskscoring/assess`: "B" lets the invite through (with an
# id in "F"); "C" refuses it "for security reasons" with a message in "H".
ASSESS_BLOCKED = "C"


def create_headless(brand, email, cookies, *, role="C", i_token=None, i_token_url=None):
    """Run the complete 2-step invite flow (`assess` -> `create`) in Python."""
    cid = cookies.get("__cuid")
    last_a_status = 500
    last_a_body = {}
    assess_id = None
    b2 = None
    f_shared = None

    max_tries = 1 if i_token else 2
    for attempt_idx in range(max_tries):
        if attempt_idx > 0:
            time.sleep(1.2)
        use_i = acquire_i_token(i_token=i_token, i_token_url=i_token_url)

        now_ms = int(time.time() * 1000)
        init_ts_ms = now_ms - random.randint(10500, 14500)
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

        last_a_status, last_a_body, assess_id, _ = assess_headless(
            brand,
            email,
            cookies,
            role=role,
            i_token=use_i,
            init_ts_ms=init_ts_ms,
            b_token=b1,
            f_token=f_shared,
        )
        if last_a_status == 200 and assess_id:
            break
        if isinstance(last_a_body, dict) and last_a_body.get("A") == ASSESS_BLOCKED:
            # Canva refused for security reasons (network / browser reputation).
            # Asking again at once only adds to the bad reputation.
            break

    if last_a_status != 200 or not assess_id:
        return last_a_status, {
            "error": "assess_rejected",
            "assess_status": last_a_status,
            "assess_response": last_a_body,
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
    if sync_playwright is None:
        raise RuntimeError("playwright is not installed")
    p = sync_playwright().start()
    b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
    ctx = b.contexts[0]
    return p, ctx, _people_page(ctx)
