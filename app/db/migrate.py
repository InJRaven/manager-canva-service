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
    # 3 is taken by _repair_join_dates_from_activity (Python, run in apply_schema).
    # 4 is taken by _merge_plan_pools (Python, run in apply_schema).
]

# Tables that carry a pool name.
_POOL_TABLES = ("teams", "invites", "order_reservations", "membership_history")
UNASSIGNED_POOL = "UNASSIGNED"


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
                ("last_active_at", "TEXT"),
                # 1 = joined_at was typed by an admin; roster scans keep it.
                ("joined_at_manual", "INTEGER NOT NULL DEFAULT 0"),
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


def _repair_join_dates_from_activity(conn: sqlite3.Connection) -> None:
    """Migration 3: undo join dates that came from Canva's "last active" report.

    On Canva Pro teams the scanner used the member's last-activity time as
    `joined_at`, and the rejoin rule then moved it forward on every scan (and
    with it any expiry computed from it). The real join can only be later than
    the first time we saw the member, or the time their order invite joined, so
    the join date becomes the earliest of those; an expiry that was derived from
    the bad date is recomputed from the repaired one.
    """
    from app.service.invites import compute_membership_expires_at

    rows = conn.execute(
        "SELECT team_id, email, joined_at, first_seen_at, subscription_days, membership_expires_at "
        "FROM team_members"
    ).fetchall()
    for r in rows:
        team_id, email, joined, first_seen, sub_days, mem_exp = (
            r[0], r[1], r[2], r[3], r[4], r[5]
        )
        inv = conn.execute(
            "SELECT joined_at FROM invites WHERE team_id = ? AND LOWER(TRIM(email)) = ? "
            "AND status = 'joined' AND joined_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (team_id, email),
        ).fetchone()
        candidates = [d for d in (joined, first_seen, inv[0] if inv else None) if d]
        if not candidates:
            continue
        fixed = min(candidates, key=str)
        if fixed == joined:
            continue
        new_exp = mem_exp
        if sub_days and (not mem_exp or mem_exp == compute_membership_expires_at(joined, sub_days)):
            new_exp = compute_membership_expires_at(fixed, sub_days)
        conn.execute(
            "UPDATE team_members SET joined_at = ?, membership_expires_at = ? "
            "WHERE team_id = ? AND email = ?",
            (fixed, new_exp, team_id, email),
        )


def _pool_after_merge(pool: str) -> str:
    """`TU_PRO` / `TU_EDU` -> `TU`; the shop-less `PRO` / `EDU` -> UNASSIGNED."""
    if pool in ("PRO", "EDU"):
        return UNASSIGNED_POOL
    for suffix in ("_PRO", "_EDU"):
        if pool.endswith(suffix) and len(pool) > len(suffix):
            return pool[: -len(suffix)]
    return pool


def _merge_plan_pools(conn: sqlite3.Connection) -> None:
    """Migration 4: one pool per shop instead of one per shop and plan.

    Pro and Edu teams of a shop differ only in seat count, so orders may go to
    either. A row the merge would make collide with a unique index (the same
    email live in both of a shop's old pools) keeps its old pool name, which
    the admin API still maps to the shop.
    """
    for table in _POOL_TABLES:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "pool" not in cols:
            continue
        pools = [r[0] for r in conn.execute(f"SELECT DISTINCT pool FROM {table} WHERE pool IS NOT NULL")]
        for old in pools:
            new = _pool_after_merge(old)
            if new != old:
                conn.execute(f"UPDATE OR IGNORE {table} SET pool = ? WHERE pool = ?", (new, old))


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
    if current < 3:
        _repair_join_dates_from_activity(conn)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (3, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        current = 3
    if current < 4:
        _merge_plan_pools(conn)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (4, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        current = 4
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
