"""Schema migration runner for the Canva Service DB.

Forward-only, numbered migrations tracked in a schema_version table.
Migration 1 is schema.sql; migration 2 adds event_cursor (plan 4.8 ack
cursor). Both are IF NOT EXISTS/INSERT OR IGNORE, so re-running either on
its own is harmless -- schema_version is what makes apply_schema skip
already-applied migrations instead of re-running them.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.db.connection import connect

_SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")

# version 2 (plan 4.8): global bot_ack_seq ack cursor for outbox purge.
# Already part of schema.sql for fresh DBs too (both are IF NOT EXISTS/
# INSERT OR IGNORE, so running it again here on an existing v1 DB is safe).
_EVENT_CURSOR_SQL = (
    "CREATE TABLE IF NOT EXISTS event_cursor "
    "(id INTEGER PRIMARY KEY CHECK(id=1), bot_ack_seq INTEGER NOT NULL DEFAULT 0);"
    "INSERT OR IGNORE INTO event_cursor(id, bot_ack_seq) VALUES (1, 0);"
)

# (version, sql) in ascending order. Append new tuples for later migrations;
# never edit or remove an already-shipped entry.
MIGRATIONS: list[tuple[int, str]] = [
    (1, _SCHEMA_SQL),
    (2, _EVENT_CURSOR_SQL),
]


def _current_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "  version INTEGER PRIMARY KEY,"
        "  applied_at TEXT NOT NULL"
        ")"
    )
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def _ensure_timed_membership_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add timed-membership columns (`subscription_days`, `membership_expires_at`)
    to `order_reservations`, `invites`, and `team_members` on pre-existing databases, plus
    `team_members.customer_name`, `invites.requested_by` and the `membership_history` table.
    """
    from app.service.history import DDL as HISTORY_DDL

    conn.executescript(HISTORY_DDL)
    for table, col_defs in (
        ("order_reservations", (("subscription_days", "INTEGER"), ("membership_expires_at", "TEXT"))),
        (
            "invites",
            (
                ("subscription_days", "INTEGER"),
                ("membership_expires_at", "TEXT"),
                # Admin username that created the order (X-Actor), for membership_history.
                ("requested_by", "TEXT"),
                # Canva role to invite with: B = Member, C = Designer (NULL = worker default).
                ("role", "TEXT"),
            ),
        ),
        (
            "team_members",
            (
                ("subscription_days", "INTEGER"),
                ("membership_expires_at", "TEXT"),
                ("customer_name", "TEXT"),
            ),
        ),
    ):
        existing_cols = {
            r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if not existing_cols:
            continue
        for col_name, col_type in col_defs:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_members_expires "
        "ON team_members(membership_expires_at) WHERE membership_expires_at IS NOT NULL"
    )


def apply_schema(conn: sqlite3.Connection) -> int:
    """Apply every migration newer than the DB's current version.

    Returns the resulting schema version. Safe to call repeatedly:
    already-applied migrations are skipped, so a second call is a no-op.
    """
    current = _current_version(conn)
    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, datetime.now(timezone.utc).isoformat()),
        )
        current = version
    _ensure_timed_membership_columns(conn)
    return current


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m app.db.migrate <db_path>", file=sys.stderr)
        return 2
    conn = connect(argv[0])
    try:
        version = apply_schema(conn)
        print(f"schema at version {version}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
