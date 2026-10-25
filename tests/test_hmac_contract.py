"""Contract tests: Bot (FakeBotClient) and Service must agree on HMAC
canonicalization even though each side builds its raw_target independently.

Plan §4.2 requires reordered query, duplicate keys, and escaped characters.
"""

import time

import httpx
import pytest

from app.security.hmac_auth import AuthError, sign, verify
from app.testing.fake_bot import FakeBotClient

SECRET = "contract-secret"


def test_query_reordering_same_signature():
    ts, nonce, body = int(time.time()), "n1", b""
    sig_a = sign(SECRET, ts, nonce, "GET", "/v1/stock?b=2&a=1", body)
    sig_b = sign(SECRET, ts, nonce, "GET", "/v1/stock?a=1&b=2", body)
    assert sig_a == sig_b
    verify(SECRET, ts, nonce, "GET", "/v1/stock?b=2&a=1", body, sig_b)


def test_duplicate_keys_either_order_verifies():
    ts, nonce, body = int(time.time()), "n2", b""
    sig = sign(SECRET, ts, nonce, "GET", "/v1/x?a=2&a=1", body)
    verify(SECRET, ts, nonce, "GET", "/v1/x?a=1&a=2", body, sig)


def test_escaped_characters_sign_verify_roundtrip():
    ts, nonce, body = int(time.time()), "n3", b""
    target = "/v1/search?q=hello world&pct=100%25&name=Nguyễn"
    sig = sign(SECRET, ts, nonce, "GET", target, body)
    verify(SECRET, ts, nonce, "GET", target, body, sig)


def test_fake_bot_signing_verifies_against_helper_directly():
    """Drive FakeBotClient's real _signed_request path via MockTransport
    (no running server) and confirm the headers it sets satisfy verify()."""
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json={"available": 1, "as_of": "2024-01-01T00:00:00Z", "inventory_revision": 1})

    client = FakeBotClient("http://testserver/v1", SECRET, transport=httpx.MockTransport(handler))
    client.get_stock("pool one")  # space in query value exercises escaping too

    request = captured["request"]
    ts = int(request.headers["X-Timestamp"])
    nonce = request.headers["X-Nonce"]
    signature = request.headers["X-Signature"]
    raw_target = request.url.raw_path.decode("ascii")

    verify(SECRET, ts, nonce, request.method, raw_target, request.content, signature)

    with pytest.raises(AuthError):
        verify(SECRET, ts, nonce, request.method, raw_target, request.content + b"x", signature)
