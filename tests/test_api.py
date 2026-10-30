import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.security import hmac_auth

SECRET = "test-secret-pytest"


@pytest.fixture(autouse=True)
def _secret_env(monkeypatch):
    monkeypatch.setenv("CANVA_API_SECRET", SECRET)
    monkeypatch.delenv("CANVA_DB_PATH", raising=False)


@pytest.fixture(autouse=True)
def _clear_nonce_cache():
    # Each test gets a clean nonce replay cache and default DB.
    from app.api import auth as auth_mod
    from app.api.routes import reset_default_db

    auth_mod._nonce_cache.clear()
    reset_default_db()
    yield
    auth_mod._nonce_cache.clear()
    reset_default_db()


@pytest.fixture
def client():
    return TestClient(app)


def _body_bytes(json_body: dict | None) -> bytes:
    if json_body is None:
        return b""
    # Serialize exactly once; this is the exact byte string both signed
    # and sent, so client signature and server body-hash always match.
    return json.dumps(json_body).encode("utf-8")


def signed_request(client, method, path, *, json_body=None, nonce=None, ts=None, secret=SECRET):
    """Perform an HMAC-signed request through the real auth path.

    path must include the query string (if any), e.g. "/v1/stock?pool=x".
    """
    body = _body_bytes(json_body)
    ts = ts if ts is not None else int(time.time())
    nonce = nonce if nonce is not None else uuid.uuid4().hex
    sig = hmac_auth.sign(secret, ts, nonce, method, path, body)
    headers = {
        "X-Timestamp": str(ts),
        "X-Nonce": nonce,
        "X-Signature": sig,
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    return client.request(method, path, content=body, headers=headers)


def test_healthz_no_auth():
    client = TestClient(app)
    for path in ("/v1/healthz", "/v1/health", "/health"):
        resp = client.get(path, params={"pool": "canva_default"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["api"] == "ok"
        assert body["service"] == "vhps-canva-service"
        assert body["database"]["connected"] is True
        assert body["stock"]["pool"] == "canva_default"
        assert "available_seats" in body["stock"]
        assert body["itoken_service"]["status"] == "skipped"
        assert "/v1/health" in body["integration_guide"]["core_endpoints"]["health"]


def test_protected_route_without_signature_rejected(client):
    resp = client.get("/v1/stock", params={"pool": "canva_default"})
    assert resp.status_code == 401


def test_protected_route_with_bad_signature_rejected(client):
    ts = int(time.time())
    nonce = uuid.uuid4().hex
    resp = client.get(
        "/v1/stock?pool=canva_default",
        headers={
            "X-Timestamp": str(ts),
            "X-Nonce": nonce,
            "X-Signature": "0" * 64,
        },
    )
    assert resp.status_code == 401


def test_protected_route_with_valid_signature_ok(client):
    resp = signed_request(client, "GET", "/v1/stock?pool=canva_default")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] == 0
    assert body["inventory_revision"] == 1
    assert "as_of" in body


def test_replayed_nonce_rejected(client):
    nonce = uuid.uuid4().hex
    ts = int(time.time())
    resp1 = signed_request(client, "GET", "/v1/stock?pool=canva_default", ts=ts, nonce=nonce)
    assert resp1.status_code == 200

    resp2 = signed_request(client, "GET", "/v1/stock?pool=canva_default", ts=ts, nonce=nonce)
    assert resp2.status_code == 401


def test_create_invite_idempotent_same_key(client):
    payload = {
        "order_code": "ORD1",
        "email": "a@b.com",
        "attempt": 1,
        "user_ref": None,
        "pool": "canva_default",
    }
    resp1 = signed_request(client, "POST", "/v1/invites", json_body=payload)
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["status"] == "queued"

    resp2 = signed_request(client, "POST", "/v1/invites", json_body=payload)
    assert resp2.status_code == 200
    assert resp2.json() == body1


def test_create_invite_same_key_different_email_conflicts(client):
    payload = {
        "order_code": "ORD2",
        "email": "a@b.com",
        "attempt": 1,
        "user_ref": None,
        "pool": "canva_default",
    }
    resp1 = signed_request(client, "POST", "/v1/invites", json_body=payload)
    assert resp1.status_code == 200

    payload2 = dict(payload, email="other@b.com")
    resp2 = signed_request(client, "POST", "/v1/invites", json_body=payload2)
    assert resp2.status_code == 409


def test_get_invite_unknown_order_404(client):
    resp = signed_request(client, "GET", "/v1/invites/NOPE")
    assert resp.status_code == 404


def test_get_invite_known_order(client):
    payload = {
        "order_code": "ORD3",
        "email": "a@b.com",
        "attempt": 1,
        "user_ref": None,
        "pool": "canva_default",
    }
    create_resp = signed_request(client, "POST", "/v1/invites", json_body=payload)
    assert create_resp.status_code == 200

    resp = signed_request(client, "GET", "/v1/invites/ORD3")
    assert resp.status_code == 200
    body = resp.json()
    assert body["order_code"] == "ORD3"
    assert body["email"] == "a@b.com"
    assert body["reservation"]["hold_state"] == "held"


def test_events_query_limit_over_bound_rejected(client):
    resp = signed_request(client, "GET", "/v1/events?after=0&limit=101")
    assert resp.status_code == 422


def test_events_query_ok(client):
    resp = signed_request(client, "GET", "/v1/events?after=0&limit=10")
    assert resp.status_code == 200
    assert resp.json() == {"events": []}


def test_cancel_invite(client):
    payload = {
        "order_code": "ORD4",
        "email": "a@b.com",
        "attempt": 1,
        "user_ref": None,
        "pool": "canva_default",
    }
    signed_request(client, "POST", "/v1/invites", json_body=payload)

    resp = signed_request(
        client, "POST", "/v1/invites/ORD4/cancel", json_body={"pool": "canva_default"}
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


def test_cancel_tombstone_blocks_late_submit_and_exposes_released_detail(client):
    cancel_resp = signed_request(
        client, "POST", "/v1/invites/ORD-TOMB/cancel", json_body={"pool": "canva_default"}
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    detail_resp = signed_request(client, "GET", "/v1/invites/ORD-TOMB")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["status"] == "cancelled"
    assert detail["reservation"]["hold_state"] == "released"
    assert detail["reservation"]["release_reason"] == "cancelled_before_accept"

    late_submit = signed_request(
        client,
        "POST",
        "/v1/invites",
        json_body={
            "order_code": "ORD-TOMB",
            "email": "late@b.com",
            "attempt": 1,
            "user_ref": None,
            "pool": "canva_default",
        },
    )
    assert late_submit.status_code == 409
    assert late_submit.json()["detail"] == "order_closed"


def test_create_invite_email_active_conflict(client):
    payload1 = {
        "order_code": "ORD-A1",
        "email": "same@b.com",
        "attempt": 1,
        "user_ref": None,
        "pool": "canva_default",
    }
    payload2 = {
        "order_code": "ORD-A2",
        "email": "same@b.com",
        "attempt": 1,
        "user_ref": None,
        "pool": "canva_default",
    }
    assert signed_request(client, "POST", "/v1/invites", json_body=payload1).status_code == 200
    resp2 = signed_request(client, "POST", "/v1/invites", json_body=payload2)
    assert resp2.status_code == 409
    assert resp2.json()["detail"] == "email_active"


def test_events_pull_and_ack_seq_header(client):
    # Tombstone cancel emits an invite.cancelled event into the outbox
    signed_request(
        client, "POST", "/v1/invites/ORD-EVT/cancel", json_body={"pool": "canva_default"}
    )
    resp = signed_request(client, "GET", "/v1/events?after=0&limit=10")
    assert resp.status_code == 200
    events = resp.json()["events"]
    assert len(events) == 1
    assert events[0]["type"] == "invite.cancelled"
    seq = events[0]["seq"]

    # Send X-Canva-Ack-Seq via GET /v1/events
    ts = int(time.time())
    nonce = uuid.uuid4().hex
    path = f"/v1/events?after={seq}&limit=10"
    sig = hmac_auth.sign(SECRET, ts, nonce, "GET", path, b"")
    resp2 = client.get(
        path,
        headers={
            "X-Timestamp": str(ts),
            "X-Nonce": nonce,
            "X-Signature": sig,
            "X-Canva-Ack-Seq": str(seq),
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["events"] == []



def test_external_api_key_and_bearer_auth(client):
    # 1. Unauthenticated request -> 401
    resp = client.get("/v1/stock?pool=canva_default")
    assert resp.status_code == 401

    # 2. Authenticated via X-API-Key
    resp_key = client.get(
        "/v1/stock?pool=canva_default",
        headers={"X-API-Key": SECRET},
    )
    assert resp_key.status_code == 200
    assert resp_key.json()["available"] == 0

    # 3. Authenticated via Authorization: Bearer
    resp_bearer = client.get(
        "/v1/stock?pool=canva_default",
        headers={"Authorization": f"Bearer {SECRET}"},
    )
    assert resp_bearer.status_code == 200
    assert resp_bearer.json()["available"] == 0

    # 4. Invalid API Key -> 401
    resp_bad = client.get(
        "/v1/stock?pool=canva_default",
        headers={"X-API-Key": "wrong-secret"},
    )
    assert resp_bad.status_code == 401
