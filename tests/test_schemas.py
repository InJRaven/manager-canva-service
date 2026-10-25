import pytest
from pydantic import ValidationError

from app.schemas.api import (
    CancelRequest,
    EventsQuery,
    InviteCreateRequest,
    InviteCreateResponse,
    InviteDetailResponse,
    ReinviteRequest,
    ReservationView,
    StockResponse,
)
from app.schemas.events import (
    Event,
    EventsResponse,
    EventType,
    FailureReason,
    HoldState,
    InviteStatus,
    Role,
)


def test_invite_status_members():
    assert {s.value for s in InviteStatus} == {
        "queued", "inviting", "invited", "revoking", "joined",
        "expired", "vanished", "cancelled", "failed", "closed",
    }


def test_event_type_members():
    assert {t.value for t in EventType} == {
        "invite.sent", "invite.joined", "invite.expired", "invite.vanished",
        "invite.waiting_capacity", "invite.cancelled", "invite.failed",
        "membership.closed", "inventory.changed", "admin.alert",
    }


def test_failure_reason_members():
    assert {r.value for r in FailureReason} == {
        "already_member", "email_active", "max_attempts", "worker_error",
        "session_error", "manual_intervention", "order_busy",
    }


def test_hold_state_members():
    assert {h.value for h in HoldState} == {"held", "released", "fulfilled"}


def test_role_members():
    assert {r.value for r in Role} == {"B", "C"}


def test_invite_create_request_valid():
    req = InviteCreateRequest(
        order_code="ORD1", email="a@b.com", attempt=1, user_ref=None, pool="canva_default",
    )
    assert req.attempt == 1
    assert req.email == "a@b.com"


def test_invite_create_request_rejects_attempt_lt_1():
    with pytest.raises(ValidationError):
        InviteCreateRequest(order_code="ORD1", email="a@b.com", attempt=0, pool="canva_default")


def test_invite_create_request_rejects_bad_email():
    with pytest.raises(ValidationError):
        InviteCreateRequest(order_code="ORD1", email="not-an-email", attempt=1, pool="canva_default")


def test_stock_response_json_round_trip():
    s = StockResponse(available=5, as_of="2025-01-01T00:00:00Z", inventory_revision=42)
    s2 = StockResponse.model_validate_json(s.model_dump_json())
    assert s2 == s


def test_invite_create_response_json_round_trip():
    r = InviteCreateResponse(
        status=InviteStatus.QUEUED,
        service_accepted_at=None,
        accepted_revision=None,
        wait_reason="waiting_capacity",
    )
    r2 = InviteCreateResponse.model_validate_json(r.model_dump_json())
    assert r2 == r


def test_event_full_parses():
    e = Event(
        seq=1,
        event_id="evt_1",
        type=EventType.INVITE_SENT,
        order_code="ORD1",
        attempt=1,
        invite_round=1,
        email="a@b.com",
        pool="canva_default",
        team_ref="team_1",
        expires_at="2025-01-01T00:00:00Z",
        hold_deadline_at="2025-01-01T00:05:00Z",
        detail={"foo": "bar"},
        at="2025-01-01T00:00:00Z",
    )
    assert e.type == EventType.INVITE_SENT
    assert e.detail == {"foo": "bar"}


def test_event_tombstone_cancelled_nulls_parse():
    e = Event(
        seq=2,
        event_id="evt_2",
        type=EventType.INVITE_CANCELLED,
        order_code="ORD1",
        attempt=None,
        invite_round=None,
        email=None,
        pool="canva_default",
        team_ref=None,
        expires_at=None,
        hold_deadline_at=None,
        detail={"hold_state": "released", "release_reason": "cancelled_before_accept"},
        at="2025-01-01T00:00:00Z",
    )
    assert e.attempt is None
    assert e.invite_round is None
    assert e.email is None
    assert e.detail["hold_state"] == "released"


def test_events_query_limit_bounds():
    with pytest.raises(ValidationError):
        EventsQuery(after=0, limit=0)
    with pytest.raises(ValidationError):
        EventsQuery(after=0, limit=101)
    assert EventsQuery(after=0, limit=1).limit == 1
    assert EventsQuery(after=0, limit=100).limit == 100
    assert EventsQuery(after=0).limit == 100


def test_events_query_after_ge_0():
    with pytest.raises(ValidationError):
        EventsQuery(after=-1)
    assert EventsQuery(after=0).after == 0


def test_reservation_view_released_parses():
    rv = ReservationView(
        hold_state=HoldState.RELEASED,
        hold_reason=None,
        hold_deadline_at=None,
        accepted_revision=None,
        team_ref=None,
        release_reason="cancelled_before_accept",
    )
    assert rv.hold_state == HoldState.RELEASED


def test_invite_detail_response_with_released_reservation():
    d = InviteDetailResponse(
        order_code="ORD1",
        status=InviteStatus.CANCELLED,
        attempt=None,
        invite_round=None,
        email=None,
        pool="canva_default",
        reservation=ReservationView(
            hold_state=HoldState.RELEASED,
            hold_reason=None,
            hold_deadline_at=None,
            accepted_revision=None,
            team_ref=None,
            release_reason="cancelled_before_accept",
        ),
        history=[],
    )
    assert d.reservation.hold_state == HoldState.RELEASED


def test_reinvite_request_valid():
    r = ReinviteRequest(email="a@b.com", attempt=1)
    assert r.attempt == 1


def test_cancel_request_valid():
    c = CancelRequest(pool="canva_default")
    assert c.pool == "canva_default"


def test_events_response_wraps_list():
    resp = EventsResponse(events=[])
    assert resp.events == []
