import hashlib
import time

import pytest

from app.security.hmac_auth import AuthError, build_signing_string, canonical_target, sign, verify

SECRET = "s3cr3t"


def test_sign_verify_round_trip():
    ts = int(time.time())
    sig = sign(SECRET, ts, "nonce1", "post", "/invite?x=1", b'{"a":1}')
    verify(SECRET, ts, "nonce1", "post", "/invite?x=1", b'{"a":1}', sig)


def test_tampered_body_rejected():
    ts = int(time.time())
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"original")
    with pytest.raises(AuthError):
        verify(SECRET, ts, "nonce1", "POST", "/invite", b"tampered", sig)


def test_tampered_method_rejected():
    ts = int(time.time())
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"body")
    with pytest.raises(AuthError):
        verify(SECRET, ts, "nonce1", "GET", "/invite", b"body", sig)


def test_tampered_target_rejected():
    ts = int(time.time())
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"body")
    with pytest.raises(AuthError):
        verify(SECRET, ts, "nonce1", "POST", "/other", b"body", sig)


def test_tampered_ts_rejected():
    ts = int(time.time())
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"body")
    with pytest.raises(AuthError):
        verify(SECRET, ts + 1, "nonce1", "POST", "/invite", b"body", sig)


def test_wrong_secret_rejected():
    ts = int(time.time())
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"body")
    with pytest.raises(AuthError):
        verify("wrong-secret", ts, "nonce1", "POST", "/invite", b"body", sig)


def test_timestamp_beyond_skew_rejected():
    now = 1_000_000
    ts = now - 301
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"body")
    with pytest.raises(AuthError):
        verify(SECRET, ts, "nonce1", "POST", "/invite", b"body", sig, now=now, max_skew_seconds=300)


def test_timestamp_within_skew_ok():
    now = 1_000_000
    ts = now - 300
    sig = sign(SECRET, ts, "nonce1", "POST", "/invite", b"body")
    verify(SECRET, ts, "nonce1", "POST", "/invite", b"body", sig, now=now, max_skew_seconds=300)


def test_canonical_target_no_query_unchanged():
    assert canonical_target("/users/42") == "/users/42"


def test_canonical_target_query_reordering_identical():
    assert canonical_target("/x?b=2&a=1") == canonical_target("/x?a=1&b=2")
    assert canonical_target("/x?a=1&b=2") == "/x?a=1&b=2"


def test_canonical_target_duplicate_keys_sorted():
    assert canonical_target("/x?a=2&a=1") == "/x?a=1&a=2"


def test_canonical_target_escaped_characters_roundtrip():
    target = "/search?q=hello world&pct=100%25&name=Nguyễn"
    result = canonical_target(target)
    # space -> %20, '%' -> %25, unicode -> percent-encoded UTF-8 bytes
    assert "%20" in result
    assert "100%25" in result  # input %25 decodes to '%', re-encodes to %25
    assert " " not in result
    # deterministic: same input always yields same output
    assert canonical_target(target) == result


def test_build_signing_string_exact_format():
    body = b""
    expected_hash = hashlib.sha256(body).hexdigest()
    s = build_signing_string(1700000000, "abc123", "get", "/ping", body)
    assert s == f"1700000000.abc123.GET./ping.{expected_hash}"
