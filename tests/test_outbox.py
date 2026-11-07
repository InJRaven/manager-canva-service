"""Tests for app/service/outbox.py: append/pull, ack cursor, delivery
retry bookkeeping, purge, and emit() envelope construction.
"""

import pytest

from app.db.connection import connect
from app.db.migrate import apply_schema
from app.schemas.events import Event, EventType
from app.service import outbox


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "outbox.db")
    apply_schema(c)
    yield c
    c.close()


def _event(event_id="evt_1", type=EventType.INVITE_SENT, **overrides):
    data = dict(
        seq=0,
        event_id=event_id,
        type=type,
        order_code="ORD1",
        attempt=1,
        invite_round=1,
        email="a@b.com",
        pool="canva_default",
        team_ref="team_1",
        expires_at=None,
        hold_deadline_at=None,
        detail={},
        at="2025-01-01T00:00:00+00:00",
    )
    data.update(overrides)
    return Event(**data)


def test_append_and_pull_ordered_with_seq(conn):
    s1 = outbox.append_event(conn, _event("evt_1"))
    s2 = outbox.append_event(conn, _event("evt_2"))
    assert s2 == s1 + 1

    events = outbox.pull(conn, after=0, limit=10)
    assert [e.event_id for e in events] == ["evt_1", "evt_2"]
    assert [e.seq for e in events] == [s1, s2]


def test_append_event_duplicate_is_idempotent(conn):
    s1 = outbox.append_event(conn, _event("evt_dup"))
    s2 = outbox.append_event(conn, _event("evt_dup"))
    assert s1 == s2
    rows = conn.execute(
        "SELECT COUNT(*) FROM events WHERE event_id = 'evt_dup'"
    ).fetchone()[0]
    assert rows == 1


def test_pull_after_and_limit(conn):
    seqs = [outbox.append_event(conn, _event(f"evt_{i}")) for i in range(5)]

    only_after_third = outbox.pull(conn, after=seqs[2], limit=10)
    assert [e.seq for e in only_after_third] == seqs[3:]

    limited = outbox.pull(conn, after=0, limit=2)
    assert [e.seq for e in limited] == seqs[:2]


def test_ack_seq_get_set_and_monotonic(conn):
    assert outbox.get_ack_seq(conn) == 0
    outbox.set_ack_seq(conn, 5)
    assert outbox.get_ack_seq(conn) == 5
    outbox.set_ack_seq(conn, 2)  # regression ignored
    assert outbox.get_ack_seq(conn) == 5
    outbox.set_ack_seq(conn, 9)
    assert outbox.get_ack_seq(conn) == 9


def test_mark_delivered_sets_timestamp(conn):
    seq = outbox.append_event(conn, _event("evt_1"))
    row = conn.execute("SELECT delivered_at FROM events WHERE seq = ?", (seq,)).fetchone()
    assert row["delivered_at"] is None

    outbox.mark_delivered(conn, seq)
    row = conn.execute("SELECT delivered_at FROM events WHERE seq = ?", (seq,)).fetchone()
    assert row["delivered_at"] is not None


def test_schedule_retry_bumps_tries_and_next_try_at(conn):
    seq = outbox.append_event(conn, _event("evt_1"))
    outbox.schedule_retry(conn, seq, "2025-01-01T00:10:00+00:00")
    outbox.schedule_retry(conn, seq, "2025-01-01T00:20:00+00:00")
    row = conn.execute(
        "SELECT tries, next_try_at FROM events WHERE seq = ?", (seq,)
    ).fetchone()
    assert row["tries"] == 2
    assert row["next_try_at"] == "2025-01-01T00:20:00+00:00"


def test_due_for_delivery_only_undelivered_and_overdue(conn):
    s_delivered = outbox.append_event(conn, _event("evt_delivered"))
    outbox.mark_delivered(conn, s_delivered)

    s_future = outbox.append_event(conn, _event("evt_future"))
    outbox.schedule_retry(conn, s_future, "2099-01-01T00:00:00+00:00")

    s_due = outbox.append_event(conn, _event("evt_due"))
    outbox.schedule_retry(conn, s_due, "2000-01-01T00:00:00+00:00")

    s_never_tried = outbox.append_event(conn, _event("evt_never_tried"))

    due = outbox.due_for_delivery(conn, now="2025-06-01T00:00:00+00:00")
    assert {e.event_id for e in due} == {"evt_due", "evt_never_tried"}


def test_purge_acked_deletes_old_acked_keeps_unacked_and_recent(conn):
    # bot_ack_seq is one monotonic number: "acked" means seq <= ack_seq, so
    # within a single ack cursor an unacked row must have a *higher* seq
    # than every acked row -- there is no such thing as an acked seq 1 with
    # an unacked seq 2 ahead of it (that is exactly the gap-free invariant).
    s_old_acked = outbox.append_event(conn, _event("evt_old_acked"))
    conn.execute(
        "UPDATE events SET created_at = ? WHERE seq = ?",
        ("2000-01-01T00:00:00+00:00", s_old_acked),
    )

    s_recent_acked = outbox.append_event(conn, _event("evt_recent_acked"))

    outbox.set_ack_seq(conn, s_recent_acked)

    s_unacked = outbox.append_event(conn, _event("evt_unacked_but_old"))
    conn.execute(
        "UPDATE events SET created_at = ? WHERE seq = ?",
        ("2000-01-01T00:00:00+00:00", s_unacked),
    )

    deleted = outbox.purge_acked(
        conn, retention_seconds=7 * 86400, now="2025-06-01T00:00:00+00:00"
    )
    assert deleted == 1

    remaining = {
        r[0] for r in conn.execute("SELECT event_id FROM events")
    }
    assert remaining == {"evt_recent_acked", "evt_unacked_but_old"}


def test_emit_builds_valid_envelope(conn):
    e = outbox.emit(
        conn,
        EventType.INVITE_JOINED,
        "ORD1",
        pool="canva_default",
        attempt=2,
        invite_round=1,
        email="a@b.com",
        team_ref="team_xxx",
    )
    assert e.seq > 0
    assert e.event_id
    assert e.type == EventType.INVITE_JOINED
    assert e.order_code == "ORD1"
    assert e.detail == {}

    pulled = outbox.pull(conn, after=0, limit=10)
    assert pulled[0].event_id == e.event_id
    assert pulled[0].seq == e.seq


def test_emit_tombstone_cancelled_nulls_round_trip(conn):
    e = outbox.emit(
        conn,
        EventType.INVITE_CANCELLED,
        "ORD1",
        pool="canva_default",
        detail={"hold_state": "released", "release_reason": "cancelled_before_accept"},
    )
    assert e.attempt is None
    assert e.invite_round is None
    assert e.email is None

    pulled = outbox.pull(conn, after=0, limit=10)
    got = pulled[0]
    assert got.attempt is None
    assert got.invite_round is None
    assert got.email is None
    assert got.detail["hold_state"] == "released"


def test_migrate_idempotent_and_v1_tables_present(tmp_path):
    c = connect(tmp_path / "migrate.db")
    try:
        version = apply_schema(c)
        assert version == 4
        version_again = apply_schema(c)
        assert version_again == 4

        tables = {
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"accounts", "teams", "invites", "events", "event_cursor"} <= tables

        row = c.execute("SELECT bot_ack_seq FROM event_cursor WHERE id = 1").fetchone()
        assert row["bot_ack_seq"] == 0

        versions = [r[0] for r in c.execute("SELECT version FROM schema_version")]
        assert versions == [1, 2, 3, 4]
    finally:
        c.close()
