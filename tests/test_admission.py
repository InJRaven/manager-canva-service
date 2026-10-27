"""Tests for app/service/invites.py: admission state machine (plan v7
§4.4/§4.5/§8.2). Uses a tmp-file DB (not :memory:) matching tests/
test_stock.py's convention.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.db.connection import connect, write_txn
from app.db.migrate import apply_schema
from app.service.invites import (
    AlreadyJoined,
    AlreadyMember,
    EmailActive,
    IdempotencyConflict,
    OrderClosed,
    PreconditionFailed,
    admit,
    cancel,
    get_detail,
    reinvite,
)

NOW_ISO = datetime.now(timezone.utc).isoformat()
POOL = "canva_default"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "admission_test.db")
    apply_schema(c)
    yield c
    c.close()


def _seed_sellable_team(conn, pool=POOL, capacity=5) -> int:
    """One sellable team: account enabled/ok, team sheet_enabled/not-paused/
    health ok, profile freshly synced, pool_available > 0.
    """
    with write_txn(conn) as txn:
        acc_cur = txn.execute(
            "INSERT INTO accounts (label, storage_state, enabled, health) "
            "VALUES (?, ?, 1, 'ok')",
            ("acc", "enc"),
        )
        account_id = acc_cur.lastrowid
        team_cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, team_name, pool, capacity_detected, members_count,
                 pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'team', ?, ?, 0, 0, 1, 0, 'ok', ?)
            """,
            (account_id, pool, capacity, NOW_ISO),
        )
        return team_cur.lastrowid


def _seed_zero_capacity_team(conn, pool=POOL) -> int:
    return _seed_sellable_team(conn, pool=pool, capacity=0)


def _seed_joined_invite(conn, email, pool=POOL):
    with write_txn(conn) as txn:
        txn.execute(
            """
            INSERT INTO invites (order_code, attempt, email, pool, status, joined_at)
            VALUES ('ORD-PRIOR', 1, ?, ?, 'joined', ?)
            """,
            (email, pool, NOW_ISO),
        )


def _events_of_type(conn, type_):
    rows = conn.execute("SELECT type FROM events WHERE type = ?", (type_,)).fetchall()
    return rows


# --- admit: idempotency ----------------------------------------------------


def test_admit_idempotent_replay_returns_same_result(conn):
    _seed_sellable_team(conn)
    first = admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    second = admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    assert first == second


def test_admit_same_key_different_email_raises_idempotency_conflict(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with pytest.raises(IdempotencyConflict):
        admit(conn, order_code="ORD-1", email="b@example.com", attempt=1, pool=POOL)


# --- admit: order_closed ----------------------------------------------------


def test_admit_after_tombstone_raises_order_closed(conn):
    _seed_sellable_team(conn)
    cancel(conn, order_code="ORD-1", pool=POOL)  # no reservation yet -> tombstone
    with pytest.raises(OrderClosed):
        admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)


# --- admit: email_active -----------------------------------------------------


def test_admit_email_active_in_pool_raises(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with pytest.raises(EmailActive):
        admit(conn, order_code="ORD-2", email="a@example.com", attempt=1, pool=POOL)


# --- admit: already_member ---------------------------------------------------


def test_admit_already_member_raises(conn):
    _seed_sellable_team(conn)
    _seed_joined_invite(conn, "a@example.com")
    with pytest.raises(AlreadyMember):
        admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)


# --- admit: waiting_capacity --------------------------------------------------


def test_admit_waiting_capacity_when_no_capacity(conn):
    _seed_zero_capacity_team(conn)
    result = admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    assert result["status"] == "queued"
    assert result["wait_reason"] == "waiting_capacity"
    assert result["service_accepted_at"] is not None
    assert result["accepted_revision"] is not None

    reservation = conn.execute(
        "SELECT hold_state, hold_reason FROM order_reservations WHERE order_code = ?",
        ("ORD-1",),
    ).fetchone()
    assert reservation["hold_state"] == "held"
    assert reservation["hold_reason"] == "waiting_capacity"

    invite = conn.execute(
        "SELECT status, wait_reason FROM invites WHERE order_code = ? AND attempt = 1",
        ("ORD-1",),
    ).fetchone()
    assert invite["status"] == "queued"
    assert invite["wait_reason"] == "waiting_capacity"

    assert len(_events_of_type(conn, "invite.waiting_capacity")) == 1


def test_admit_waiting_capacity_reentry_does_not_double_emit(conn):
    _seed_zero_capacity_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    # idempotent replay of the same key -- must not emit a second event
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    assert len(_events_of_type(conn, "invite.waiting_capacity")) == 1


# --- admit: happy accept -------------------------------------------------------


def test_admit_happy_accept_bumps_revision_and_holds_active(conn):
    _seed_sellable_team(conn)
    before_revision = conn.execute(
        "SELECT revision FROM inventory_meta WHERE id = 1"
    ).fetchone()[0]

    result = admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    assert result["status"] == "queued"
    assert result["wait_reason"] is None
    assert result["service_accepted_at"] is not None
    assert result["accepted_revision"] == before_revision + 1

    reservation = conn.execute(
        "SELECT hold_state, hold_reason, accepted_revision FROM order_reservations "
        "WHERE order_code = ?",
        ("ORD-1",),
    ).fetchone()
    assert reservation["hold_state"] == "held"
    assert reservation["hold_reason"] == "active"
    assert reservation["accepted_revision"] == before_revision + 1

    invite = conn.execute(
        "SELECT status, invite_round FROM invites WHERE order_code = ? AND attempt = 1",
        ("ORD-1",),
    ).fetchone()
    assert invite["status"] == "queued"
    assert invite["invite_round"] is None


# --- cancel ----------------------------------------------------------------


def test_cancel_fulfilled_raises_already_joined(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE order_reservations SET hold_state = 'fulfilled' WHERE order_code = ?",
            ("ORD-1",),
        )
    with pytest.raises(AlreadyJoined):
        cancel(conn, order_code="ORD-1", pool=POOL)


def test_cancel_held_sets_cancel_requested(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    result = cancel(conn, order_code="ORD-1", pool=POOL)
    assert result == {"status": "cancelled"}
    row = conn.execute(
        "SELECT cancel_requested FROM order_reservations WHERE order_code = ?",
        ("ORD-1",),
    ).fetchone()
    assert row["cancel_requested"] == 1


def test_cancel_held_pool_mismatch_raises_precondition_failed(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with pytest.raises(PreconditionFailed):
        cancel(conn, order_code="ORD-1", pool="other_pool")


def test_cancel_already_released_is_idempotent(conn):
    _seed_sellable_team(conn)
    cancel(conn, order_code="ORD-1", pool=POOL)  # creates tombstone
    result = cancel(conn, order_code="ORD-1", pool=POOL)  # idempotent replay
    assert result == {"status": "cancelled"}


def test_cancel_no_reservation_creates_tombstone_and_emits_cancelled(conn):
    result = cancel(conn, order_code="ORD-1", pool=POOL)
    assert result == {"status": "cancelled"}
    row = conn.execute(
        "SELECT hold_state, release_reason FROM order_reservations WHERE order_code = ?",
        ("ORD-1",),
    ).fetchone()
    assert row["hold_state"] == "released"
    assert row["release_reason"] == "cancelled_before_accept"
    assert len(_events_of_type(conn, "invite.cancelled")) == 1


# --- reinvite ----------------------------------------------------------------


def test_reinvite_without_expired_prior_raises_precondition_failed(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with pytest.raises(PreconditionFailed):
        reinvite(conn, order_code="ORD-1", email="a@example.com", attempt=2)


def test_reinvite_with_expired_prior_creates_next_attempt_queued(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE invites SET status = 'expired' WHERE order_code = ? AND attempt = 1",
            ("ORD-1",),
        )

    result = reinvite(conn, order_code="ORD-1", email="a2@example.com", attempt=2)
    assert result["status"] == "queued"

    invite = conn.execute(
        "SELECT status, invite_round, email FROM invites WHERE order_code = ? AND attempt = 2",
        ("ORD-1",),
    ).fetchone()
    assert invite["status"] == "queued"
    assert invite["invite_round"] is None
    assert invite["email"] == "a2@example.com"


# --- get_detail --------------------------------------------------------------


def test_get_detail_none_when_unknown(conn):
    assert get_detail(conn, "ORD-UNKNOWN") is None


def test_get_detail_returns_latest_attempt_and_reservation_and_history(conn):
    _seed_sellable_team(conn)
    admit(conn, order_code="ORD-1", email="a@example.com", attempt=1, pool=POOL)
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE invites SET status = 'expired' WHERE order_code = ? AND attempt = 1",
            ("ORD-1",),
        )
    reinvite(conn, order_code="ORD-1", email="a2@example.com", attempt=2)

    detail = get_detail(conn, "ORD-1")
    assert detail["attempt"] == 2
    assert detail["email"] == "a2@example.com"
    assert detail["status"] == "queued"
    assert detail["reservation"]["hold_state"] == "held"
    assert detail["reservation"]["hold_reason"] == "active"
    assert len(detail["history"]) == 1
    assert detail["history"][0]["attempt"] == 1
    assert detail["history"][0]["status"] == "expired"
