"""Multi-format Canva cookie parser and validator (plan v7 §7.7, v8 §4).

Supports 4 input formats:
  1. Playwright storage_state JSON (`{"cookies": [...]}`)
  2. Cookie-Editor JSON (`[{"name": ..., "value": ..., "domain": ...}]`)
  3. Netscape `cookies.txt` (tab-separated lines)
  4. Raw `Cookie:` header (`"CAZ=...; __cuid=..."` or `"Cookie: CAZ=...; ..."`)

Trust boundaries:
  - Filters out non-Canva domains when domain metadata is present.
  - Validates required session cookies (default: `CAZ`, `__cuid`).
  - Never includes cookie values in exception messages.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

DEFAULT_REQUIRED_COOKIES: tuple[str, ...] = ("CAZ", "__cuid")


class CookieValidationError(ValueError):
    """Raised when cookie input cannot be parsed or lacks required cookies."""


def _is_canva_domain(domain: str | None) -> bool:
    if not domain:
        return True
    d = domain.strip().lower().lstrip(".")
    return d == "canva.com" or d.endswith(".canva.com")


def parse_canva_cookies(
    raw_text: str,
    *,
    required_cookies: tuple[str, ...] = DEFAULT_REQUIRED_COOKIES,
) -> dict[str, str]:
    """Parse any of the 4 supported cookie formats into a `{name: value}` dict."""
    text = (raw_text or "").strip()
    if not text:
        raise CookieValidationError("empty cookie input")

    cookies: dict[str, str] = {}

    if text.startswith("{") or text.startswith("["):
        try:
            data: Any = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CookieValidationError("invalid JSON cookie format") from exc

        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            # Format 1: Playwright storage_state JSON
            for item in data["cookies"]:
                if not isinstance(item, dict):
                    continue
                if not _is_canva_domain(item.get("domain")):
                    continue
                name = item.get("name")
                val = item.get("value")
                if isinstance(name, str) and isinstance(val, str) and name:
                    cookies[name] = val
        elif isinstance(data, list):
            # Format 2: Cookie-Editor JSON list
            for item in data:
                if not isinstance(item, dict):
                    continue
                if not _is_canva_domain(item.get("domain")):
                    continue
                name = item.get("name")
                val = item.get("value")
                if isinstance(name, str) and isinstance(val, str) and name:
                    cookies[name] = val
        elif isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and k:
                    cookies[k] = v
        else:
            raise CookieValidationError("unsupported JSON cookie structure")

    elif "\t" in text or text.startswith("# Netscape") or text.startswith("# HTTP Cookie File"):
        # Format 3: Netscape cookies.txt
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("#") and not s.startswith("#HttpOnly_"):
                continue
            if s.startswith("#HttpOnly_"):
                s = s[len("#HttpOnly_") :]
            parts = s.split("\t")
            if len(parts) < 7:
                continue
            domain, _flag, _path, _secure, _exp, name, val = parts[:7]
            if _is_canva_domain(domain) and name:
                cookies[name.strip()] = val.strip()

    else:
        # Format 4: Cookie header string
        header_body = text
        if header_body.lower().startswith("cookie:"):
            header_body = header_body[len("cookie:") :].strip()
        for part in header_body.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                cookies[k] = v

    if not cookies:
        raise CookieValidationError("no canva.com cookies found in input")

    missing = [req for req in required_cookies if not cookies.get(req)]
    if missing:
        raise CookieValidationError(f"missing required cookies: {', '.join(missing)}")

    return cookies


def to_storage_state_json(cookies: dict[str, str]) -> str:
    """Serialize `{name: value}` cookies into canonical Playwright storage_state JSON."""
    cookie_list = [
        {
            "name": name,
            "value": cookies[name],
            "domain": ".canva.com",
            "path": "/",
            "secure": True,
            "httpOnly": name in ("CAZ", "CID"),
        }
        for name in sorted(cookies.keys())
    ]
    return json.dumps({"cookies": cookie_list, "origins": []}, separators=(",", ":"))


def compute_cookie_hash(raw_or_cookies: str | dict[str, str]) -> str:
    """Return SHA-256 hex digest of raw text or canonicalized cookie dict."""
    if isinstance(raw_or_cookies, dict):
        payload = to_storage_state_json(raw_or_cookies)
    else:
        payload = raw_or_cookies.strip()
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

