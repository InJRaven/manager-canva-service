"""HMAC auth dependency for the Bot -> Service internal API.

Nonce replay protection here is in-process only: a dict of
nonce -> expiry, guarded by a lock, evicted lazily on each check. This
is fine for a single worker process; production must move this to a
shared store (e.g. Redis) once the service runs with >1 process/instance,
or replay protection only holds per-process.
"""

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
    """FastAPI dependency enforcing Bot->Service HMAC auth.

    Reads X-Timestamp/X-Nonce/X-Signature, rebuilds the raw target from
    request.url, reads the raw body bytes once (Starlette caches them so
    the route's own body parsing reuses the same bytes), and delegates to
    hmac_auth.verify(). Any failure -> generic 401 (no detail leak).
    """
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

        verify(_get_secret(), ts, nonce, request.method, raw_target, body, signature)

        if not _check_and_remember_nonce(nonce, time.time()):
            raise AuthError("nonce replayed")
    except (AuthError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="unauthorized") from exc
