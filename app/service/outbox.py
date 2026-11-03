"""Service -> Bot event outbox (plan v7 §4.6/§4.7/§4.8).

Append-only `events` table plus the single-row `event_cursor.bot_ack_seq`
ack/retention cursor. No HTTP routes, no webhook sender, no admission/
reservation logic here -- only the outbox primitives: append (idempotent
by event_id), pull, delivery/retry bookkeeping, ack, and purge.

Cursor invariant (plan §4.7): callers (webhook delivery AND pull) both
process/dedupe by event_id, but only a *pull* result may be used to
advance a "last seen" cursor, and only after the whole batch returned by
pull() has been committed by the caller -- this module hands back a
contiguous `seq > after ORDER BY seq ASC` slice for exactly that reason.
This module never computes or exposes `max(seq)` as a cursor; it is the
caller's job to only advance past a batch it fully committed.

Payload storage choice: the `events.payload` column stores the Event
envelope JSON *minus* `seq` (seq is the DB-assigned identity, not part of
the envelope's content -- storing it would mean rewriting payload after
insert for append_event, and would go stale if it ever disagreed with the
column). `seq` is re-injected from the row when rebuilding an Event.

Transaction ownership: every mutating function here (append_event,
set_ack_seq, mark_delivered, schedule_retry, purge_acked) opens its own
write_txn, matching app/service/stock.py's convention for write
primitives. Callers must not already be inside a write_txn.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.db.connection import write_txn
from app.schemas.events import Event, EventType


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(seq=row["seq"], **json.loads(row["payload"]))


def append_event(conn: sqlite3.Connection, event: Event | dict) -> int:
    """Insert one outbox event, return its seq.

    Idempotent by event_id: a duplicate is a no-op that returns the
    existing row's seq instead of inserting a second row.
    """
    if not isinstance(event, Event):
        event = Event.model_validate({"seq": 0, **event})
    data = event.model_dump(mode="json", exclude={"seq"})
    payload = json.dumps(data)

    with write_txn(conn) as txn:
        existing = txn.execute(
            "SELECT seq FROM events WHERE event_id = ?", (data["event_id"],)
        ).fetchone()
        if existing is not None:
            return existing["seq"]
        cur = txn.execute(
            "INSERT INTO events (event_id, type, payload) VALUES (?, ?, ?)",
            (data["event_id"], data["type"], payload),
        )
        return cur.lastrowid


def pull(conn: sqlite3.Connection, after: int, limit: int) -> list[Event]:
    """Events with seq > after, oldest first, capped at limit."""
    rows = conn.execute(
        "SELECT seq, payload FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
        (after, limit),
    ).fetchall()
    return [_row_to_event(row) for row in rows]


def get_ack_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT bot_ack_seq FROM event_cursor WHERE id = 1").fetchone()
    return row["bot_ack_seq"] if row is not None else 0


def set_ack_seq(conn: sqlite3.Connection, seq: int) -> None:
    """Advance the ack cursor. Monotonic: a lower/equal seq is ignored,
    never regresses bot_ack_seq (MAX() in SQL makes this a single atomic
    statement instead of a read-then-write race).
    """
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE event_cursor SET bot_ack_seq = MAX(bot_ack_seq, ?) WHERE id = 1",
            (seq,),
        )


def mark_delivered(conn: sqlite3.Connection, seq: int) -> None:
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE events SET delivered_at = ? WHERE seq = ?",
            (datetime.now(timezone.utc).isoformat(), seq),
        )


def schedule_retry(conn: sqlite3.Connection, seq: int, next_try_at: str) -> None:
    """Bump tries and set the next retry time (ISO-8601 string, same TEXT
    timestamp convention as the rest of this schema).
    """
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE events SET tries = tries + 1, next_try_at = ? WHERE seq = ?",
            (next_try_at, seq),
        )


def due_for_delivery(conn: sqlite3.Connection, now: str) -> list[Event]:
    """Undelivered events whose next_try_at is unset or already past."""
    rows = conn.execute(
        "SELECT seq, payload FROM events "
        "WHERE delivered_at IS NULL AND (next_try_at IS NULL OR next_try_at <= ?) "
        "ORDER BY seq ASC",
        (now,),
    ).fetchall()
    return [_row_to_event(row) for row in rows]


def purge_acked(conn: sqlite3.Connection, retention_seconds: int, now: str) -> int:
    """Delete events that are both acked (seq <= bot_ack_seq) and older
    than retention_seconds (plan §4.8: never purges on delivered_at alone,
    since pull can deliver without a successful webhook). Returns rows
    deleted.
    """
    cutoff = (datetime.fromisoformat(now) - timedelta(seconds=retention_seconds)).isoformat()
    with write_txn(conn) as txn:
        ack_seq = txn.execute(
            "SELECT bot_ack_seq FROM event_cursor WHERE id = 1"
        ).fetchone()[0]
        cur = txn.execute(
            "DELETE FROM events WHERE seq <= ? AND created_at <= ?",
            (ack_seq, cutoff),
        )
        return cur.rowcount


def emit(
    conn: sqlite3.Connection,
    type: EventType,
    order_code: str,
    *,
    pool: str,
    attempt: int | None = None,
    invite_round: int | None = None,
    email: str | None = None,
    team_ref: str | None = None,
    expires_at: datetime | None = None,
    hold_deadline_at: datetime | None = None,
    detail: dict | None = None,
) -> Event:
    """Build a plan §4.6 envelope and append it. attempt/invite_round/
    email are nullable for the invite.cancelled tombstone-before-accept
    case; detail defaults to {}.
    # TODO(P2): real webhook sender -- this only writes the outbox row.
    """
    event = Event(
        seq=0,
        event_id=str(uuid4()),
        type=type,
        order_code=order_code,
        attempt=attempt,
        invite_round=invite_round,
        email=email,
        pool=pool,
        team_ref=team_ref,
        expires_at=expires_at,
        hold_deadline_at=hold_deadline_at,
        detail=detail or {},
        at=datetime.now(timezone.utc),
    )
    seq = append_event(conn, event)
    # Imported here: history imports this module's Event types.
    from app.service import history

    history.record_from_event(conn, event)
    return event.model_copy(update={"seq": seq})
