"""HMAC and API-Key auth dependency for the Canva Service API.

Supports two authentication schemes:
  1. API Key / Bearer Token (`X-API-Key: <key>` or `Authorization: Bearer <key>`)
     - Ideal for external integrations (bots, webhooks, shops, external scripts).
     - Token is compared in constant time against `CANVA_API_SECRET`.
  2. HMAC request signing (`X-Timestamp`, `X-Nonce`, `X-Signature`)
     - Bot-to-service internal protocol with replay protection.
"""

import hmac
import os
import threading
import time

from fastapi import HTTPException, Request

from app.security.hmac_auth import AuthError, verify

# STUB: fallback secret used only when CANVA_API_SECRET is unset (e.g. local
# dev/tests). Real deployments must set CANVA_API_SECRET; never rely on this.
_DEFAULT_TEST_SECRET = "test-secret-do-not-use-in-prod"

# Must match the max_skew_seconds passed to verify() below -- a nonce only
# needs to be remembered as long as its timestamp could still pass the skew
# check.
_NONCE_TTL_SECONDS = 300

_nonce_cache: dict[str, float] = {}
_nonce_lock = threading.Lock()


def _get_secret() -> str:
    return os.environ.get("CANVA_API_SECRET") or _DEFAULT_TEST_SECRET


def _check_and_remember_nonce(nonce: str, now: float) -> bool:
    """Return True if nonce is fresh, remembering it. False if replayed."""
    with _nonce_lock:
        expired = [n for n, exp in _nonce_cache.items() if exp <= now]
        for n in expired:
            del _nonce_cache[n]
        if nonce in _nonce_cache:
            return False
        _nonce_cache[nonce] = now + _NONCE_TTL_SECONDS
        return True


async def require_hmac_auth(request: Request) -> None:
    """FastAPI dependency enforcing API Key or HMAC auth.

    1. Checks for API Key in `X-API-Key` or `Authorization: Bearer ...`.
    2. Falls back to HMAC signature verification (`X-Timestamp`, `X-Nonce`, `X-Signature`).
    """
    secret = _get_secret()

    # --- 1. Check API Key / Bearer auth (for external consumers) ---
    api_key_header = request.headers.get("X-API-Key")
    auth_header = request.headers.get("Authorization")
    token = None
    if api_key_header:
        token = api_key_header.strip()
    elif auth_header and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()

    if token is not None:
        if hmac.compare_digest(token, secret):
            return
        raise HTTPException(status_code=401, detail="unauthorized")

    # --- 2. Fall back to HMAC signature auth ---
    try:
        ts_header = request.headers.get("X-Timestamp")
        nonce = request.headers.get("X-Nonce")
        signature = request.headers.get("X-Signature")
        if ts_header is None or nonce is None or signature is None:
            raise AuthError("missing auth headers")
        ts = int(ts_header)

        raw_target = request.url.path
        if request.url.query:
            raw_target = f"{raw_target}?{request.url.query}"

        body = await request.body()

        verify(secret, ts, nonce, request.method, raw_target, body, signature)

        if not _check_and_remember_nonce(nonce, time.time()):
            raise AuthError("nonce replayed")
    except (AuthError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
