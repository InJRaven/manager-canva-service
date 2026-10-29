"""Thin sqlite3 connection + transaction layer for the Canva Service DB.

No business logic here -- just correctness primitives: PRAGMAs, a
BEGIN IMMEDIATE write-transaction context manager (plan 5.1 atomicity
requirement for reservation/inventory writes), and small helpers for the
inventory_revision counter and api_nonces cleanup.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection with WAL + foreign_keys + busy_timeout set.

    isolation_level=None puts sqlite3 in autocommit mode so BEGIN/COMMIT/
    ROLLBACK below are explicit, not driver-managed. Row factory is
    sqlite3.Row so callers can access columns by name.

    Note: ":memory:" cannot use WAL (SQLite falls back to "memory" mode
    silently); use a real file path when the WAL guarantee matters.
    """
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def write_txn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE / COMMIT, with ROLLBACK on any exception.

    BEGIN IMMEDIATE grabs the write lock up front instead of on first
    write, so reservation/inventory transactions fail fast on contention
    instead of deadlocking (plan 5.1 atomicity requirement).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_conn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """No-op wrapper marking a block as read-only.

    SQLite autocommits outside an explicit BEGIN, so reads need no lock
    of their own. This exists only so call sites can say "read_conn" vs
    "write_txn" and mean it.
    # ponytail: no snapshot isolation beyond SQLite's own autocommit read;
    # upgrade to an explicit "BEGIN DEFERRED" read txn if a caller ever
    # needs a multi-statement consistent read snapshot.
    """
    yield conn


def bump_inventory_revision(conn: sqlite3.Connection) -> int:
    """Increment inventory_meta.revision by 1, return the new value.

    Caller must run this inside the same write_txn as the inventory-
    affecting change it guards (plan 5.1). Business rule for *when* to
    bump is out of scope here.
    # TODO(P2): wire into reservation/invite state transitions.
    """
    row = conn.execute(
        "UPDATE inventory_meta SET revision = revision + 1 WHERE id = 1 RETURNING revision"
    ).fetchone()
    return row[0]


def cleanup_expired_nonces(conn: sqlite3.Connection, now: str | None = None) -> int:
    """Delete api_nonces rows whose expires_at <= now. Returns rows deleted.

    expires_at/now are ISO-8601 strings (lexicographic order == chronological
    order for that format), matching the TEXT timestamp convention used
    elsewhere in this schema.
    """
    if now is None:
        now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute("DELETE FROM api_nonces WHERE expires_at <= ?", (now,))
    return cur.rowcount
