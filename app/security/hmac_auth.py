"""Shared HMAC-SHA256 signing/verification for Bot<->Service internal API.

Stdlib-only by design: this module must be copy-pasteable verbatim into the
separate Bot repo and behave identically there. Do not import anything
outside hmac/hashlib/time/urllib.parse.

Signing string: "{ts}.{nonce}.{method}.{canonical_target}.{sha256_hex(body)}"

Nonce replay protection is OUT OF SCOPE here -- the caller (or a nonce
store) is responsible for rejecting reused nonces. This module only checks
timestamp skew and signature validity.
"""

import hashlib
import hmac
import time
from urllib.parse import parse_qsl, quote

# RFC3986 unreserved chars (A-Za-z0-9-._~) are left unescaped by quote()
# by default; "safe" adds the remaining unreserved chars to that set so
# everything else (space, %, unicode, /, etc.) gets percent-encoded.
_SAFE = "-._~"


class AuthError(Exception):
    pass


def canonical_target(raw_target: str) -> str:
    path, sep, query = raw_target.partition("?")
    if not sep:
        return path
    pairs = parse_qsl(query, keep_blank_values=True)
    pairs.sort(key=lambda kv: (kv[0], kv[1]))
    rebuilt = "&".join(
        f"{quote(k, safe=_SAFE)}={quote(v, safe=_SAFE)}" for k, v in pairs
    )
    return f"{path}?{rebuilt}"


def build_signing_string(ts: int, nonce: str, method: str, raw_target: str, body: bytes) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{ts}.{nonce}.{method.upper()}.{canonical_target(raw_target)}.{body_hash}"


def sign(secret: str, ts: int, nonce: str, method: str, raw_target: str, body: bytes) -> str:
    """Return the hex X-Signature."""
    msg = build_signing_string(ts, nonce, method, raw_target, body)
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(
    secret: str,
    ts: int,
    nonce: str,
    method: str,
    raw_target: str,
    body: bytes,
    signature: str,
    *,
    now: int | None = None,
    max_skew_seconds: int = 300,
) -> None:
    """Raise AuthError on any failure; return None on success.

    Checks timestamp skew (abs(now - ts) <= max_skew_seconds) and the
    signature via a constant-time comparison (hmac.compare_digest).
    Nonce replay tracking is the caller's job, not this function's.
    """
    if now is None:
        now = int(time.time())
    if abs(now - ts) > max_skew_seconds:
        raise AuthError("timestamp skew exceeded")
    expected = sign(secret, ts, nonce, method, raw_target, body)
    if not hmac.compare_digest(expected, signature):
        raise AuthError("signature mismatch")
