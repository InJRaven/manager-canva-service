"""Stock/inventory computation layer (plan v7 S6 "Mo hinh ton kho v7").

Pure math + DB reads/writes over the existing schema (app/db/schema.sql).
No scheduler, no browser worker, no HTTP routes here -- only the stock
formula and the order_reservations hold primitives admission will later
build on top of (plan S7.4).
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

from app.db.connection import bump_inventory_revision, write_txn

# plan 3.3/6.4: CANVA_TEAM_STOCK_HARD_STALE_SECONDS, default 6h.
DEFAULT_HARD_STALE_SECONDS = 21600


class ReservationError(Exception):
    """Raised on reservation-state conflicts (duplicate hold, etc.)."""


def _account_sellable(conn: sqlite3.Connection, account_id: int) -> bool:
    row = conn.execute(
        "SELECT enabled, health FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()
    return row is not None and row["enabled"] == 1 and row["health"] == "ok"


def hard_stale(team: sqlite3.Row, now: datetime, hard_stale_seconds: int) -> bool:
    """plan 3.3/6.4: a team whose profile snapshot is older than this age
    drops out of /stock entirely, regardless of the other sellability gates.
    No profile_synced_at at all (never synced) counts as stale (fail closed).
    """
    synced_at = team["profile_synced_at"]
    if not synced_at:
        return True
    synced = datetime.fromisoformat(synced_at)
    if synced.tzinfo is None:
        synced = synced.replace(tzinfo=timezone.utc)
    return (now - synced).total_seconds() > hard_stale_seconds


def team_free_seats(conn: sqlite3.Connection, team: sqlite3.Row) -> int:
    """Effective free capacity of one team; 0 if any sellability gate fails.

    Gates (plan 3.2/7.10): sheet_enabled=1 AND ops_paused=0 AND
    teams.health='ok' AND the owning account is enabled with health='ok'.

    capacity = capacity_override if set (not NULL) else capacity_detected
    (plan 6.3). free = max(0, capacity - members_count - pending_count).
    """
    if not (
        team["sheet_enabled"] == 1
        and team["ops_paused"] == 0
        and team["health"] == "ok"
        and _account_sellable(conn, team["account_id"])
    ):
        return 0

    capacity = team["capacity_override"]
    if capacity is None:
        capacity = team["capacity_detected"] or 0
    free = capacity - team["members_count"] - team["pending_count"]
    return max(0, free)


def pool_available(conn: sqlite3.Connection, pool: str) -> tuple[int, int]:
    """plan 6.3 "Cong thuc stock phia Service, khong double-count":

        pool_raw_free = SUM(team_free of teams sheet_enabled=1 AND
                             ops_paused=0 AND health/session usable, in pool)
        pool_stock    = max(0, pool_raw_free - unassigned_entitlement_hold)

    This module has no browser-worker/scheduler yet to sync a held
    reservation's entitlement into a team's members/pending snapshot (plan
    6.3's synthetic_assigned_hold <-> physical Pending transition is wired
    up later -- out of scope here, see module docstring). So at this layer
    every hold_state='held' order_reservation in the pool is, by
    construction, "not yet reflected in a team's members/pending snapshot"
    per 6.3 -- this covers both synthetic_assigned_hold and
    unassigned_entitlement_hold in one pass instead of splitting them.
    fulfilled reservations are excluded (plan 6.3 "quan trong": a Member
    was already observed, already counted via members_count) and so are
    released ones (entitlement gone).
    # TODO(P2): once the browser worker starts writing invite entitlements
    # into team pending_snapshot, re-split this into per-team
    # synthetic_assigned_hold vs pool-level unassigned_entitlement_hold so a
    # hold already represented physically stops being subtracted here too.

    Returns (available, inventory_revision), read together inside one
    BEGIN DEFERRED read transaction so the pair is snapshot-consistent
    (plan 6.4 freshness; connection.py's read_conn ponytail note calls out
    exactly this upgrade).
    """
    now = datetime.now(timezone.utc)
    hard_stale_seconds = int(
        os.environ.get("CANVA_TEAM_STOCK_HARD_STALE_SECONDS", DEFAULT_HARD_STALE_SECONDS)
    )

    conn.execute("BEGIN DEFERRED")
    try:
        teams = conn.execute("SELECT * FROM teams WHERE pool = ?", (pool,)).fetchall()
        raw_free = sum(
            team_free_seats(conn, team)
            for team in teams
            if not hard_stale(team, now, hard_stale_seconds)
        )
        held_count = conn.execute(
            "SELECT COUNT(*) FROM order_reservations WHERE pool = ? AND hold_state = 'held'",
            (pool,),
        ).fetchone()[0]
        revision = conn.execute(
            "SELECT revision FROM inventory_meta WHERE id = 1"
        ).fetchone()[0]
    finally:
        conn.execute("COMMIT")

    return max(0, raw_free - held_count), revision


def create_hold(
    conn: sqlite3.Connection,
    order_code: str,
    pool: str,
    team_id: int | None,
    hold_reason: str,
    accepted_revision: int,
    service_accepted_at: str,
) -> None:
    """First Service admission for an order (plan 7.4 Case A): insert a
    `held` order_reservation and bump inventory_revision atomically.

    Enforces the order_reservations PK: an order with any existing
    *non-released* reservation cannot get a second one (plan "one
    order_reservation per order"). A released tombstone already closes the
    order_code permanently (plan 409 order_closed); re-creating a hold on
    top of that hits the PK and raises sqlite3.IntegrityError, which is the
    correct hard failure here.
    # TODO(P2): admission layer should turn that IntegrityError into the
    # API's 409 order_closed response; not this primitive's job.
    """
    with write_txn(conn) as txn:
        existing = txn.execute(
            "SELECT hold_state FROM order_reservations WHERE order_code = ?",
            (order_code,),
        ).fetchone()
        if existing is not None and existing["hold_state"] != "released":
            raise ReservationError(
                f"order_code {order_code!r} already has a "
                f"{existing['hold_state']} reservation"
            )

        txn.execute(
            """
            INSERT INTO order_reservations
                (order_code, pool, team_id, hold_state, hold_reason,
                 service_accepted_at, accepted_revision)
            VALUES (?, ?, ?, 'held', ?, ?, ?)
            """,
            (order_code, pool, team_id, hold_reason, service_accepted_at, accepted_revision),
        )
        bump_inventory_revision(txn)


def release_hold(conn: sqlite3.Connection, order_code: str, release_reason: str) -> None:
    """Explicit safe cancel (plan 6.1 Layer C `released`): flips hold_state
    to released + records released_at/release_reason + bumps revision.
    Idempotent: a no-op if already released (no second bump).
    """
    with write_txn(conn) as txn:
        row = txn.execute(
            "SELECT hold_state FROM order_reservations WHERE order_code = ?",
            (order_code,),
        ).fetchone()
        if row is None or row["hold_state"] == "released":
            return

        txn.execute(
            """
            UPDATE order_reservations
               SET hold_state = 'released',
                   released_at = ?,
                   release_reason = ?
             WHERE order_code = ?
            """,
            (datetime.now(timezone.utc).isoformat(), release_reason, order_code),
        )
        bump_inventory_revision(txn)


def fulfill_hold(conn: sqlite3.Connection, order_code: str) -> None:
    """Verified join (plan 6.1 Layer C `fulfilled`): physical Member now
    owns the seat. Idempotent: a no-op if already fulfilled (no second
    bump).
    # TODO(P2): admission/reconcile layer should reject fulfilling an
    # already-released reservation; this primitive trusts the caller.
    """
    with write_txn(conn) as txn:
        row = txn.execute(
            "SELECT hold_state FROM order_reservations WHERE order_code = ?",
            (order_code,),
        ).fetchone()
        if row is None or row["hold_state"] == "fulfilled":
            return

        txn.execute(
            """
            UPDATE order_reservations
               SET hold_state = 'fulfilled',
                   fulfilled_at = ?
             WHERE order_code = ?
            """,
            (datetime.now(timezone.utc).isoformat(), order_code),
        )
        bump_inventory_revision(txn)


def create_cancel_tombstone(
    conn: sqlite3.Connection,
    order_code: str,
    pool: str,
    release_reason: str = "cancelled_before_accept",
) -> None:
    """Cancel-before-accept (plan 6.1/line 545): insert an already-released
    reservation with service_accepted_at/accepted_revision NULL so the PK on
    order_code permanently closes the order (plan 409 order_closed). If any
    reservation already exists for this order_code (tombstone or real
    hold), this is a no-op -- idempotent per plan, never resurrects or
    overwrites an existing row.
    """
    with write_txn(conn) as txn:
        existing = txn.execute(
            "SELECT 1 FROM order_reservations WHERE order_code = ?", (order_code,)
        ).fetchone()
        if existing is not None:
            return

        txn.execute(
            """
            INSERT INTO order_reservations
                (order_code, pool, team_id, hold_state, hold_reason,
                 service_accepted_at, accepted_revision, released_at, release_reason)
            VALUES (?, ?, NULL, 'released', ?, NULL, NULL, ?, ?)
            """,
            (
                order_code,
                pool,
                release_reason,
                datetime.now(timezone.utc).isoformat(),
                release_reason,
            ),
        )
        bump_inventory_revision(txn)
