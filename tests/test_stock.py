"""Tests for app/service/stock.py: team/pool stock math + reservation hold
primitives (plan v7 S6, S7.4). Uses a tmp-file DB (not :memory:) so WAL
mode actually applies, matching tests/test_db.py's convention.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db.connection import connect, write_txn
from app.db.migrate import apply_schema
from app.service.stock import (
    ReservationError,
    create_cancel_tombstone,
    create_hold,
    fulfill_hold,
    hard_stale,
    pool_available,
    release_hold,
    team_free_seats,
)

NOW_ISO = datetime.now(timezone.utc).isoformat()


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "stock_test.db")
    apply_schema(c)
    yield c
    c.close()


def _account(conn, enabled=1, health="ok") -> int:
    with write_txn(conn) as txn:
        cur = txn.execute(
            "INSERT INTO accounts (label, storage_state, enabled, health) "
            "VALUES (?, ?, ?, ?)",
            ("acc", "enc", enabled, health),
        )
        return cur.lastrowid


def _team(
    conn,
    account_id,
    pool="p1",
    capacity_detected=None,
    capacity_override=None,
    members_count=0,
    pending_count=0,
    sheet_enabled=1,
    ops_paused=0,
    health="ok",
    profile_synced_at=NOW_ISO,
) -> int:
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, team_name, pool, capacity_detected, capacity_override,
                 members_count, pending_count, sheet_enabled, ops_paused, health,
                 profile_synced_at)
            VALUES (?, 'team', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                pool,
                capacity_detected,
                capacity_override,
                members_count,
                pending_count,
                sheet_enabled,
                ops_paused,
                health,
                profile_synced_at,
            ),
        )
        return cur.lastrowid


def _revision(conn) -> int:
    return conn.execute("SELECT revision FROM inventory_meta WHERE id = 1").fetchone()[0]


def _row(conn, team_id):
    return conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()


# --- team_free_seats ---------------------------------------------------


def test_team_free_seats_override_beats_detected(conn):
    acc = _account(conn)
    tid = _team(conn, acc, capacity_detected=10, capacity_override=3, members_count=1)
    assert team_free_seats(conn, _row(conn, tid)) == 2


def test_team_free_seats_floored_at_zero_when_oversold(conn):
    acc = _account(conn)
    tid = _team(conn, acc, capacity_detected=5, members_count=4, pending_count=3)
    assert team_free_seats(conn, _row(conn, tid)) == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sheet_enabled": 0},
        {"ops_paused": 1},
        {"health": "session_expired"},
    ],
)
def test_team_free_seats_gated_teams_contribute_zero(conn, kwargs):
    acc = _account(conn)
    tid = _team(conn, acc, capacity_detected=10, **kwargs)
    assert team_free_seats(conn, _row(conn, tid)) == 0


def test_team_free_seats_unhealthy_account_contributes_zero(conn):
    acc = _account(conn, health="session_expired")
    tid = _team(conn, acc, capacity_detected=10)
    assert team_free_seats(conn, _row(conn, tid)) == 0


# --- hard_stale ---------------------------------------------------------


def test_hard_stale_predicate(conn):
    acc = _account(conn)
    now = datetime.now(timezone.utc)
    fresh = _row(conn, _team(conn, acc, profile_synced_at=now.isoformat()))
    stale = _row(
        conn, _team(conn, acc, profile_synced_at=(now - timedelta(hours=7)).isoformat())
    )
    assert hard_stale(fresh, now, 21600) is False
    assert hard_stale(stale, now, 21600) is True


# --- pool_available ------------------------------------------------------


def test_pool_available_sums_two_teams_same_pool(conn):
    acc = _account(conn)
    _team(conn, acc, pool="p1", capacity_detected=5, members_count=2)  # free=3
    _team(conn, acc, pool="p1", capacity_override=4, capacity_detected=10,
          members_count=1, pending_count=1)  # free=2
    available, revision = pool_available(conn, "p1")
    assert available == 5
    assert revision == _revision(conn)


def test_pool_available_held_reservation_subtracts(conn):
    acc = _account(conn)
    tid = _team(conn, acc, pool="p1", capacity_detected=5)  # free=5
    create_hold(conn, "ORD-1", "p1", tid, "active", 1, NOW_ISO)
    available, revision = pool_available(conn, "p1")
    assert available == 4
    assert revision == _revision(conn)


def test_pool_available_released_reservation_does_not_subtract(conn):
    acc = _account(conn)
    tid = _team(conn, acc, pool="p1", capacity_detected=5)  # free=5
    create_hold(conn, "ORD-1", "p1", tid, "active", 1, NOW_ISO)
    release_hold(conn, "ORD-1", "cancelled")
    available, revision = pool_available(conn, "p1")
    assert available == 5
    assert revision == _revision(conn)


def test_pool_available_excludes_hard_stale_team(conn, monkeypatch):
    monkeypatch.setenv("CANVA_TEAM_STOCK_HARD_STALE_SECONDS", "60")
    acc = _account(conn)
    stale_at = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    _team(conn, acc, pool="p1", capacity_detected=5, profile_synced_at=stale_at)
    available, _ = pool_available(conn, "p1")
    assert available == 0


# --- create_hold / release_hold / fulfill_hold / create_cancel_tombstone --


def test_create_hold_inserts_held_and_bumps_revision(conn):
    before = _revision(conn)
    create_hold(conn, "ORD-1", "p1", None, "active", 1, NOW_ISO)
    row = conn.execute(
        "SELECT hold_state FROM order_reservations WHERE order_code = ?", ("ORD-1",)
    ).fetchone()
    assert row["hold_state"] == "held"
    assert _revision(conn) == before + 1


def test_create_hold_duplicate_raises(conn):
    create_hold(conn, "ORD-1", "p1", None, "active", 1, NOW_ISO)
    with pytest.raises(ReservationError):
        create_hold(conn, "ORD-1", "p1", None, "active", 2, NOW_ISO)


def test_release_hold_flips_state_bumps_revision_and_is_idempotent(conn):
    create_hold(conn, "ORD-1", "p1", None, "active", 1, NOW_ISO)
    before = _revision(conn)
    release_hold(conn, "ORD-1", "cancelled")
    row = conn.execute(
        "SELECT hold_state, release_reason FROM order_reservations WHERE order_code = ?",
        ("ORD-1",),
    ).fetchone()
    assert row["hold_state"] == "released"
    assert row["release_reason"] == "cancelled"
    after_first = _revision(conn)
    assert after_first == before + 1

    release_hold(conn, "ORD-1", "cancelled")  # idempotent: no second bump
    assert _revision(conn) == after_first


def test_fulfill_hold_flips_to_fulfilled(conn):
    create_hold(conn, "ORD-1", "p1", None, "active", 1, NOW_ISO)
    before = _revision(conn)
    fulfill_hold(conn, "ORD-1")
    row = conn.execute(
        "SELECT hold_state, fulfilled_at FROM order_reservations WHERE order_code = ?",
        ("ORD-1",),
    ).fetchone()
    assert row["hold_state"] == "fulfilled"
    assert row["fulfilled_at"] is not None
    assert _revision(conn) == before + 1


def test_create_cancel_tombstone_closes_unseen_order(conn):
    before = _revision(conn)
    create_cancel_tombstone(conn, "ORD-NEW", "p1")
    row = conn.execute(
        "SELECT hold_state, service_accepted_at, accepted_revision, release_reason "
        "FROM order_reservations WHERE order_code = ?",
        ("ORD-NEW",),
    ).fetchone()
    assert row["hold_state"] == "released"
    assert row["service_accepted_at"] is None
    assert row["accepted_revision"] is None
    assert row["release_reason"] == "cancelled_before_accept"
    assert _revision(conn) == before + 1


def test_create_cancel_tombstone_idempotent_if_reservation_exists(conn):
    create_hold(conn, "ORD-1", "p1", None, "active", 1, NOW_ISO)
    before = _revision(conn)
    create_cancel_tombstone(conn, "ORD-1", "p1")  # no-op: held reservation already exists
    row = conn.execute(
        "SELECT hold_state FROM order_reservations WHERE order_code = ?", ("ORD-1",)
    ).fetchone()
    assert row["hold_state"] == "held"  # untouched
    assert _revision(conn) == before  # no extra bump
