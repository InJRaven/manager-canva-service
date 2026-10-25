"""Fake Bot client for driving the Service's internal API in tests/dev.

Signs every request exactly like the real Bot will (app/security/hmac_auth.py
is meant to be copy-pasted verbatim into the Bot repo). This is the reference
implementation the real Bot mirrors.
"""

from __future__ import annotations

import secrets
import time
from urllib.parse import quote, urlencode

import httpx

from app.schemas.api import CancelRequest, InviteCreateRequest, ReinviteRequest
from app.security import hmac_auth


class FakeBotClient:
    def __init__(self, base_url: str, secret: str, *, transport: httpx.BaseTransport | None = None):
        self._secret = secret
        # Path prefix of base_url (e.g. "/v1"): the server's real request
        # target includes it, so it must be part of what we sign.
        self._base_path = httpx.URL(base_url).path.rstrip("/")
        self._client = httpx.Client(base_url=base_url, transport=transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "FakeBotClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _signed_request(self, method: str, path_with_query: str, body: bytes) -> httpx.Response:
        ts = int(time.time())
        nonce = secrets.token_hex(16)
        raw_target = self._base_path + path_with_query
        signature = hmac_auth.sign(self._secret, ts, nonce, method, raw_target, body)
        headers = {
            "X-Timestamp": str(ts),
            "X-Nonce": nonce,
            "X-Signature": signature,
        }
        # Body is already-serialized JSON bytes; declare the type so FastAPI
        # parses it. The signed bytes are exactly what is sent.
        if body:
            headers["Content-Type"] = "application/json"
        return self._client.request(method, path_with_query, content=body, headers=headers)

    def get_stock(self, pool: str) -> httpx.Response:
        return self._signed_request("GET", f"/stock?{urlencode({'pool': pool})}", b"")

    def create_invite(
        self,
        order_code: str,
        email: str,
        attempt: int,
        pool: str,
        user_ref: str | None = None,
    ) -> httpx.Response:
        body = (
            InviteCreateRequest(order_code=order_code, email=email, attempt=attempt, pool=pool, user_ref=user_ref)
            .model_dump_json()
            .encode()
        )
        return self._signed_request("POST", "/invites", body)

    def get_invite(self, order_code: str) -> httpx.Response:
        return self._signed_request("GET", f"/invites/{quote(order_code, safe='')}", b"")

    def reinvite(self, order_code: str, email: str, attempt: int) -> httpx.Response:
        body = ReinviteRequest(email=email, attempt=attempt).model_dump_json().encode()
        return self._signed_request("POST", f"/invites/{quote(order_code, safe='')}/reinvite", body)

    def cancel(self, order_code: str, pool: str) -> httpx.Response:
        body = CancelRequest(pool=pool).model_dump_json().encode()
        return self._signed_request("POST", f"/invites/{quote(order_code, safe='')}/cancel", body)

    def get_events(self, after: int, limit: int = 100) -> httpx.Response:
        qs = urlencode({"after": after, "limit": limit})
        return self._signed_request("GET", f"/events?{qs}", b"")
