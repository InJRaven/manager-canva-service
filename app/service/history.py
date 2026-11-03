"""Membership history: every invite, join, kick and departure, per team.

Each row snapshots the team (name, Canva id, pool, owner's Canva email and
name) and the member (Canva name, admin-entered customer name) at the time of
the event, so it stays readable after a team is renamed or a member is gone.
Kicks are recorded before the team_members row is deleted for that reason.
Writing history never breaks the operation that triggered it.
"""

import logging
import sqlite3
from datetime import datetime, timezone

from app.db.connection import write_txn
from app.schemas.events import Event, EventType

logger = logging.getLogger(__name__)

INVITED = "invited"
JOINED = "joined"
KICKED = "kicked"
EXPIRED_KICKED = "expired_kicked"
LEFT = "left"
ACTIONS = (INVITED, JOINED, KICKED, EXPIRED_KICKED, LEFT)

# Actor recorded for changes the service makes on its own.
WORKER_ACTOR = "worker"
CANVA_ACTOR = "canva"

DDL = """
CREATE TABLE IF NOT EXISTS membership_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  action TEXT NOT NULL,
  member_email TEXT NOT NULL,
  team_id INTEGER,
  team_name TEXT,
  external_team_id TEXT,
  pool TEXT,
  owner_email TEXT,         -- Canva account that owns the team
  owner_name TEXT,
  member_name TEXT,         -- Canva display name of the member
  customer_name TEXT,       -- admin-entered customer label (team_members.customer_name)
  order_code TEXT,
  actor TEXT,               -- admin username, 'worker' (auto) or 'canva' (seen on Canva)
  reason TEXT,              -- code, e.g. subscription_expired, removed_by_admin
  note TEXT                 -- free text typed by the admin when kicking
);
CREATE INDEX IF NOT EXISTS idx_membership_history_at ON membership_history(at);
CREATE INDEX IF NOT EXISTS idx_membership_history_team ON membership_history(team_id, at);
CREATE INDEX IF NOT EXISTS idx_membership_history_email ON membership_history(member_email);
"""


def actor_from_header(value: str | None) -> str | None:
    """Sanitize the X-Actor header sent by the admin API (the logged-in username)."""
    value = (value or "").strip()
    return value[:64] or None


def record_in_txn(
    txn: sqlite3.Connection,
    *,
    action: str,
    member_email: str,
    team_id: int | None,
    actor: str | None,
    reason: str | None = None,
    order_code: str | None = None,
    note: str | None = None,
    at: str | None = None,
) -> None:
    member_email = member_email.strip().lower()
    team = member = None
    if team_id is not None:
        team = txn.execute(
            """
            SELECT t.team_name, t.external_team_id, t.pool, a.owner_email, a.owner_name
              FROM teams t
              LEFT JOIN accounts a ON a.id = t.account_id
             WHERE t.id = ?
            """,
            (team_id,),
        ).fetchone()
        member = txn.execute(
            "SELECT display_name, customer_name FROM team_members "
            "WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
            (team_id, member_email),
        ).fetchone()
    txn.execute(
        """
        INSERT INTO membership_history
            (at, action, member_email, team_id, team_name, external_team_id, pool,
             owner_email, owner_name, member_name, customer_name, order_code, actor,
             reason, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            at or datetime.now(timezone.utc).isoformat(),
            action,
            member_email,
            team_id,
            team["team_name"] if team else None,
            team["external_team_id"] if team else None,
            team["pool"] if team else None,
            team["owner_email"] if team else None,
            team["owner_name"] if team else None,
            member["display_name"] if member else None,
            member["customer_name"] if member else None,
            order_code,
            actor,
            reason,
            (note or "").strip()[:500] or None,
        ),
    )


def record(conn: sqlite3.Connection, **fields) -> None:
    """Write one history row in its own transaction (caller must not hold one)."""
    try:
        with write_txn(conn) as txn:
            record_in_txn(txn, **fields)
    except Exception:
        logger.exception("membership history write failed: %s", fields.get("action"))


def requested_by(conn: sqlite3.Connection, order_code: str | None) -> str | None:
    if not order_code:
        return None
    row = conn.execute(
        "SELECT requested_by FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
        (order_code,),
    ).fetchone()
    return row["requested_by"] if row else None


def record_from_event(conn: sqlite3.Connection, event: Event) -> None:
    """Mirror invite.sent / invite.joined outbox events. Kicks are recorded by
    their callers inside the kick transaction, while the member row still exists."""
    if event.type == EventType.INVITE_SENT:
        action = INVITED
    elif event.type == EventType.INVITE_JOINED:
        action = JOINED
    else:
        return
    if not event.email:
        return

    team_id = int(event.team_ref) if event.team_ref and str(event.team_ref).isdigit() else None
    if team_id is None:
        row = conn.execute(
            "SELECT team_id FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
            (event.order_code,),
        ).fetchone()
        team_id = row["team_id"] if row else None

    actor = requested_by(conn, event.order_code) or WORKER_ACTOR
    record(
        conn,
        action=action,
        member_email=event.email,
        team_id=team_id,
        actor=actor,
        reason=event.detail.get("reason"),
        order_code=event.order_code,
        at=event.at.isoformat(),
    )
