"""Admission layer (plan v7 §4.4/§4.5/§8.2): turns a Bot `/invites` submit
into an `invites` attempt row + `order_reservations` hold, enforcing the
(order_code, attempt) idempotency key and the email/pool/membership guards
before any write happens.

No HTTP routes, no worker/scheduler, no schemas changes here -- only the
admission state machine itself (admit/get_detail/cancel/reinvite).

Transaction strategy (see module-level note in the task brief this file
implements): `app/service/stock.py` and `app/service/outbox.py` each open
their own `write_txn` and cannot be nested inside another one (BEGIN
IMMEDIATE does not nest in sqlite3). So:

- All idempotency/guard checks in `admit` are plain reads on `conn` before
  any write is attempted.
- The happy-accept path (brand new order_code, capacity available) needs
  the revision bump + reservation insert + invites insert to commit as one
  atomic unit, because a partial write there would orphan a reservation
  without its invite row (or vice versa) if the process died in between.
  That path inlines all three statements in a single `write_txn` opened by
  this module, instead of calling `stock.create_hold` (which would be a
  second, separate transaction).
- The waiting_capacity path reuses the same "insert reservation + insert
  invite" shape (still one atomic `write_txn` in this module) since it is
  also a first-ever accept for the order_code, just with hold_reason
  'waiting_capacity' instead of 'active'.
- `cancel`'s tombstone-before-accept branch calls `stock.
  create_cancel_tombstone` directly (its own txn) since that is already a
  single-statement-equivalent primitive with its own idempotency guard, and
  nothing else needs to commit atomically with it here.
- `outbox.emit` is always called AFTER the write_txn above has committed,
  per the brief: events are an outbox, not required to be in the same
  transaction as the inventory write.
- Partial unique indexes (uq_active_attempt_order, uq_active_email_pool,
  uq_joined_email_pool, uq_order_invite_round) are the concurrency backstop
  for races this module's plain-read guards cannot fully close under
  concurrent writers; inserts are wrapped in try/except sqlite3.IntegrityError
  and mapped to the appropriate typed error below.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone

from app.db.connection import bump_inventory_revision, write_txn
from app.schemas.events import EventType
from app.service import outbox
from app.service.stock import create_cancel_tombstone, pool_available

ACTIVE_STATUSES = ("queued", "inviting", "invited", "revoking", "vanished")


class AdmissionError(Exception):
    """Base class for all admission-layer typed errors (plan §4.4 409s)."""


class IdempotencyConflict(AdmissionError):
    """Same (order_code, attempt) but a different email/pool."""


class OrderClosed(AdmissionError):
    """order_reservations for this order_code is already released."""


class EmailActive(AdmissionError):
    """email already has a running invite in this pool."""


class AlreadyMember(AdmissionError):
    """email is already a live (joined) member of this pool."""


class AlreadyJoined(AdmissionError):
    """cancel() on an order whose reservation is already fulfilled."""


class PreconditionFailed(AdmissionError):
    """Caller-side precondition not met (pool mismatch on cancel, no
    expired prior attempt on reinvite, etc.).
    """


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_subscription_days(explicit_days: int | None = None) -> int | None:
    """Resolve effective `subscription_days` from explicit request param or `CANVA_DEFAULT_SUBSCRIPTION_DAYS`."""
    if explicit_days is not None:
        return int(explicit_days) if int(explicit_days) > 0 else None
    env_val = os.environ.get("CANVA_DEFAULT_SUBSCRIPTION_DAYS", "").strip()
    if env_val:
        try:
            parsed = int(env_val)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return None


def compute_membership_expires_at(
    joined_at_iso: str | None, subscription_days: int | None
) -> str | None:
    """Calculate `membership_expires_at` (`joined_at + timedelta(days=subscription_days)`)."""
    if not joined_at_iso or not subscription_days or int(subscription_days) <= 0:
        return None
    try:
        dt = datetime.fromisoformat(str(joined_at_iso))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt + timedelta(days=int(subscription_days))).isoformat()
    except (ValueError, TypeError):
        return None


def _reservation_row(conn: sqlite3.Connection, order_code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM order_reservations WHERE order_code = ?", (order_code,)
    ).fetchone()


def _invite_row_for_attempt(
    conn: sqlite3.Connection, order_code: str, attempt: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM invites WHERE order_code = ? AND attempt = ?",
        (order_code, attempt),
    ).fetchone()


def _result_from_rows(invite: sqlite3.Row, reservation: sqlite3.Row | None) -> dict:
    sub_days = (
        invite["subscription_days"]
        if "subscription_days" in invite.keys() and invite["subscription_days"] is not None
        else (
            reservation["subscription_days"]
            if reservation and "subscription_days" in reservation.keys()
            else None
        )
    )
    return {
        "status": invite["status"],
        "wait_reason": invite["wait_reason"],
        "service_accepted_at": reservation["service_accepted_at"] if reservation else None,
        "accepted_revision": reservation["accepted_revision"] if reservation else None,
        "subscription_days": sub_days,
    }



def _is_active_pool_member(conn: sqlite3.Connection, pool: str, email: str) -> bool:
    """Return True if email is actively a member of pool.

    If team_members table exists and does NOT contain this email in any team of this pool,
    any prior 'joined' invite for this email is stale (user was kicked/left) and is
    auto-healed to 'closed'.
    """
    joined = conn.execute(
        "SELECT 1 FROM invites WHERE pool = ? AND LOWER(TRIM(email)) = LOWER(TRIM(?)) AND status = 'joined' LIMIT 1",
        (pool, email),
    ).fetchone()
    if joined is None:
        return False

    try:
        has_synced_roster = conn.execute(
            """
            SELECT 1 FROM team_members tm
            JOIN teams t ON tm.team_id = t.id
            WHERE t.pool = ?
            LIMIT 1
            """,
            (pool,),
        ).fetchone()
        if has_synced_roster is not None:
            in_team = conn.execute(
                """
                SELECT 1 FROM team_members tm
                JOIN teams t ON tm.team_id = t.id
                WHERE t.pool = ? AND LOWER(TRIM(tm.email)) = LOWER(TRIM(?))
                LIMIT 1
                """,
                (pool, email),
            ).fetchone()
            if in_team is None:
                # Member was removed from the team! Auto-heal stale invite row to 'closed'
                conn.execute(
                    """
                    UPDATE invites
                       SET status = 'closed',
                           closed_at = COALESCE(closed_at, CURRENT_TIMESTAMP),
                           updated_at = CURRENT_TIMESTAMP
                     WHERE pool = ? AND LOWER(TRIM(email)) = LOWER(TRIM(?)) AND status = 'joined'
                    """,
                    (pool, email),
                )
                return False
    except sqlite3.OperationalError:
        pass

    return True


def admit(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    email: str,
    attempt: int,
    pool: str,
    user_ref: str | None = None,
    subscription_days: int | None = None,
) -> dict:
    """Plan §4.4 POST /invites + §4.5 idempotency key (order_code, attempt).

    Raises IdempotencyConflict, OrderClosed, EmailActive, or AlreadyMember
    on the respective guard failures (all 409s at the API layer, mapped
    there -- this module only raises typed exceptions). Returns a dict with
    status/wait_reason/service_accepted_at/accepted_revision on success
    (including the queued/waiting_capacity and idempotent-replay cases).
    """
    eff_days = resolve_subscription_days(subscription_days)
    existing_invite = _invite_row_for_attempt(conn, order_code, attempt)
    if existing_invite is not None:
        if existing_invite["email"] != email or existing_invite["pool"] != pool:
            raise IdempotencyConflict(
                f"(order_code={order_code!r}, attempt={attempt}) already used "
                f"with a different email/pool"
            )
        reservation = _reservation_row(conn, order_code)
        return _result_from_rows(existing_invite, reservation)

    reservation = _reservation_row(conn, order_code)
    if reservation is not None and reservation["hold_state"] == "released":
        raise OrderClosed(f"order_code {order_code!r} is already closed")

    active_email = conn.execute(
        "SELECT 1 FROM invites WHERE pool = ? AND email = ? "
        "AND status IN ({}) LIMIT 1".format(",".join("?" * len(ACTIVE_STATUSES))),
        (pool, email, *ACTIVE_STATUSES),
    ).fetchone()
    if active_email is not None:
        raise EmailActive(f"email {email!r} already has an active invite in pool {pool!r}")

    if _is_active_pool_member(conn, pool, email):
        raise AlreadyMember(f"email {email!r} is already a live member of pool {pool!r}")

    available, revision = pool_available(conn, pool)

    if available <= 0:
        return _admit_waiting_capacity(
            conn,
            order_code=order_code,
            email=email,
            attempt=attempt,
            pool=pool,
            user_ref=user_ref,
            subscription_days=eff_days,
            reservation=reservation,
        )

    return _admit_happy_accept(
        conn,
        order_code=order_code,
        email=email,
        attempt=attempt,
        pool=pool,
        user_ref=user_ref,
        subscription_days=eff_days,
    )


def _admit_happy_accept(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    email: str,
    attempt: int,
    pool: str,
    user_ref: str | None,
    subscription_days: int | None = None,
) -> dict:
    """Brand new order_code, capacity available: atomically bump the
    inventory revision, insert the `held`/`active` reservation, and insert
    the queued invites row, all in one write_txn (see module docstring for
    why this cannot be stock.create_hold + a separate insert).
    """
    now = _now()
    try:
        with write_txn(conn) as txn:
            revision = bump_inventory_revision(txn)
            txn.execute(
                """
                INSERT INTO order_reservations
                    (order_code, pool, team_id, hold_state, hold_reason,
                     service_accepted_at, accepted_revision, subscription_days)
                VALUES (?, ?, NULL, 'held', 'active', ?, ?, ?)
                """,
                (order_code, pool, now, revision, subscription_days),
            )
            txn.execute(
                """
                INSERT INTO invites
                    (order_code, attempt, email, pool, status, wait_reason, user_ref, subscription_days)
                VALUES (?, ?, ?, ?, 'queued', NULL, ?, ?)
                """,
                (order_code, attempt, email, pool, user_ref, subscription_days),
            )
    except sqlite3.IntegrityError as exc:
        raise _map_integrity_error(conn, order_code, attempt, email, pool, exc) from exc

    return {
        "status": "queued",
        "wait_reason": None,
        "service_accepted_at": now,
        "accepted_revision": revision,
        "subscription_days": subscription_days,
    }


def _admit_waiting_capacity(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    email: str,
    attempt: int,
    pool: str,
    user_ref: str | None,
    subscription_days: int | None = None,
    reservation: sqlite3.Row | None,
) -> dict:
    """Plan §4.5 "Nếu đã accept nhưng capacity biến mất trước click": not a
    failure. First-ever entry into waiting_capacity for this order_code
    inserts the held/waiting_capacity reservation; a second attempt (e.g.
    reinvite racing with capacity loss) just adds another queued invites
    row against the existing reservation. invite.waiting_capacity is
    emitted exactly once -- only when this call is the one that actually
    creates the reservation (first time entering the wait), per the brief.
    """
    now = _now()
    first_time_waiting = reservation is None
    eff_days = (
        subscription_days
        if subscription_days is not None
        else (
            reservation["subscription_days"]
            if reservation and "subscription_days" in reservation.keys()
            else None
        )
    )

    try:
        with write_txn(conn) as txn:
            if reservation is None:
                revision = bump_inventory_revision(txn)
                txn.execute(
                    """
                    INSERT INTO order_reservations
                        (order_code, pool, team_id, hold_state, hold_reason,
                         service_accepted_at, accepted_revision, waiting_since, subscription_days)
                    VALUES (?, ?, NULL, 'held', 'waiting_capacity', ?, ?, ?, ?)
                    """,
                    (order_code, pool, now, revision, now, eff_days),
                )
                service_accepted_at = now
                accepted_revision = revision
            else:
                service_accepted_at = reservation["service_accepted_at"]
                accepted_revision = reservation["accepted_revision"]
                if reservation["hold_reason"] != "waiting_capacity":
                    txn.execute(
                        """
                        UPDATE order_reservations
                           SET hold_reason = 'waiting_capacity',
                               waiting_since = ?
                         WHERE order_code = ?
                        """,
                        (now, order_code),
                    )
                    bump_inventory_revision(txn)

            txn.execute(
                """
                INSERT INTO invites
                    (order_code, attempt, email, pool, status, wait_reason, user_ref, subscription_days)
                VALUES (?, ?, ?, ?, 'queued', 'waiting_capacity', ?, ?)
                """,
                (order_code, attempt, email, pool, user_ref, eff_days),
            )
    except sqlite3.IntegrityError as exc:
        raise _map_integrity_error(conn, order_code, attempt, email, pool, exc) from exc

    if first_time_waiting:
        outbox.emit(
            conn,
            EventType.INVITE_WAITING_CAPACITY,
            order_code,
            pool=pool,
            attempt=attempt,
            email=email,
            detail={"waiting_since": now},
        )

    return {
        "status": "queued",
        "wait_reason": "waiting_capacity",
        "service_accepted_at": service_accepted_at,
        "accepted_revision": accepted_revision,
        "subscription_days": eff_days,
    }


def _map_integrity_error(
    conn: sqlite3.Connection,
    order_code: str,
    attempt: int,
    email: str,
    pool: str,
    exc: sqlite3.IntegrityError,
) -> AdmissionError:
    """Concurrency backstop: a partial unique index fired under a race that
    our plain-read guards above did not catch. Re-read state and map to the
    same typed error the equivalent plain-read check would have raised.
    """
    reservation = _reservation_row(conn, order_code)
    if reservation is not None and reservation["hold_state"] == "released":
        return OrderClosed(f"order_code {order_code!r} is already closed")

    active_email = conn.execute(
        "SELECT 1 FROM invites WHERE pool = ? AND email = ? "
        "AND status IN ({}) LIMIT 1".format(",".join("?" * len(ACTIVE_STATUSES))),
        (pool, email, *ACTIVE_STATUSES),
    ).fetchone()
    if active_email is not None:
        return EmailActive(f"email {email!r} already has an active invite in pool {pool!r}")

    if _is_active_pool_member(conn, pool, email):
        return AlreadyMember(f"email {email!r} is already a live member of pool {pool!r}")

    existing_invite = _invite_row_for_attempt(conn, order_code, attempt)
    if existing_invite is not None:
        if existing_invite["email"] != email or existing_invite["pool"] != pool:
            return IdempotencyConflict(
                f"(order_code={order_code!r}, attempt={attempt}) already used "
                f"with a different email/pool"
            )

    return AdmissionError(str(exc))


def get_detail(conn: sqlite3.Connection, order_code: str) -> dict | None:
    """Plan §4.4 GET /invites/{order_code}: latest attempt + reservation +
    history of prior attempts. None if the order_code is unknown entirely
    (no reservation AND no invite row at all).
    """
    invites = conn.execute(
        "SELECT * FROM invites WHERE order_code = ? ORDER BY attempt DESC",
        (order_code,),
    ).fetchall()
    reservation = _reservation_row(conn, order_code)

    if not invites and reservation is None:
        return None

    latest = invites[0] if invites else None
    history = [
        {
            "attempt": row["attempt"],
            "invite_round": row["invite_round"],
            "email": row["email"],
            "pool": row["pool"],
            "status": row["status"],
        }
        for row in invites[1:]
    ]

    sub_days = (
        latest["subscription_days"]
        if latest and "subscription_days" in latest.keys() and latest["subscription_days"] is not None
        else (
            reservation["subscription_days"]
            if reservation and "subscription_days" in reservation.keys()
            else None
        )
    )
    mem_exp = (
        latest["membership_expires_at"]
        if latest and "membership_expires_at" in latest.keys() and latest["membership_expires_at"]
        else (
            reservation["membership_expires_at"]
            if reservation and "membership_expires_at" in reservation.keys()
            else None
        )
    )

    return {
        "attempt": latest["attempt"] if latest else None,
        "invite_round": latest["invite_round"] if latest else None,
        "email": latest["email"] if latest else None,
        "pool": latest["pool"] if latest else (reservation["pool"] if reservation else None),
        "status": (
            latest["status"]
            if latest
            else ("cancelled" if reservation and reservation["hold_state"] == "released" else None)
        ),
        "subscription_days": sub_days,
        "joined_at": latest["joined_at"] if latest and "joined_at" in latest.keys() else None,
        "membership_expires_at": mem_exp,
        "reservation": (
            {
                "hold_state": reservation["hold_state"],
                "hold_reason": reservation["hold_reason"],
                "hold_deadline_at": reservation["hold_deadline_at"],
                "accepted_revision": reservation["accepted_revision"],
                "team_ref": reservation["team_id"],
                "release_reason": reservation["release_reason"],
                "subscription_days": sub_days,
                "membership_expires_at": mem_exp,
            }
            if reservation is not None
            else None
        ),
        "history": history,
    }


def cancel(conn: sqlite3.Connection, *, order_code: str, pool: str) -> dict:
    """Plan §4.4 POST /invites/{order_code}/cancel -- "serialization barrier
    cho refund". pool is the caller's expected pool, checked against a
    `held` reservation's pool as a precondition guard.
    """
    reservation = _reservation_row(conn, order_code)

    if reservation is None:
        create_cancel_tombstone(conn, order_code, pool)
        outbox.emit(
            conn,
            EventType.INVITE_CANCELLED,
            order_code,
            pool=pool,
            attempt=None,
            invite_round=None,
            detail={"hold_state": "released", "release_reason": "cancelled_before_accept"},
        )
        return {"status": "cancelled"}

    if reservation["hold_state"] == "fulfilled":
        raise AlreadyJoined(f"order_code {order_code!r} is already joined")

    if reservation["hold_state"] == "released":
        return {"status": "cancelled"}

    # held
    if reservation["pool"] != pool:
        raise PreconditionFailed(
            f"order_code {order_code!r} is held in pool {reservation['pool']!r}, "
            f"not {pool!r}"
        )

    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE order_reservations SET cancel_requested = 1 WHERE order_code = ?",
            (order_code,),
        )
    # TODO(P2): actual release (flip hold_state to released, bump revision,
    # emit invite.cancelled/membership.closed) is worker/reconcile scope
    # per plan §8.2 "cancel_requested can overlay ... -> cancelled(reservation
    # released) OR joined(reservation fulfilled)"; this call only raises the
    # flag.
    return {"status": "cancelled"}


def reinvite(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    email: str,
    attempt: int,
    subscription_days: int | None = None,
) -> dict:
    """Plan §4.4 POST /invites/{order_code}/reinvite: requires a prior
    attempt (attempt - 1) whose status is 'expired'. Creates a new attempt
    row at `attempt` with status='queued', invite_round left NULL (plan
    §4.5: "round tiếp theo chỉ bị tiêu hao khi invite.sent thật sự xảy ra" --
    the actual round assignment is worker scope, not admission's).
    """
    prior = _invite_row_for_attempt(conn, order_code, attempt - 1)
    if prior is None or prior["status"] != "expired":
        raise PreconditionFailed(
            f"order_code {order_code!r} has no expired attempt {attempt - 1} to reinvite from"
        )

    reservation = _reservation_row(conn, order_code)
    pool = prior["pool"]
    eff_days = (
        int(subscription_days)
        if subscription_days is not None and int(subscription_days) > 0
        else (
            prior["subscription_days"]
            if "subscription_days" in prior.keys() and prior["subscription_days"] is not None
            else (
                reservation["subscription_days"]
                if reservation and "subscription_days" in reservation.keys()
                else None
            )
        )
    )

    try:
        with write_txn(conn) as txn:
            if subscription_days is not None and reservation is not None:
                txn.execute(
                    "UPDATE order_reservations SET subscription_days = ? WHERE order_code = ?",
                    (eff_days, order_code),
                )
            txn.execute(
                """
                INSERT INTO invites
                    (order_code, attempt, email, pool, status, wait_reason, subscription_days)
                VALUES (?, ?, ?, ?, 'queued', NULL, ?)
                """,
                (order_code, attempt, email, pool, eff_days),
            )
    except sqlite3.IntegrityError as exc:
        raise _map_integrity_error(conn, order_code, attempt, email, pool, exc) from exc

    return {
        "status": "queued",
        "wait_reason": None,
        "service_accepted_at": reservation["service_accepted_at"] if reservation else None,
        "accepted_revision": reservation["accepted_revision"] if reservation else None,
        "subscription_days": eff_days,
    }
