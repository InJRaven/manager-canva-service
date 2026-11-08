"""Worker scheduler, invite executor, and crash-safe reconcile engine (plan v7 §7.4-§7.13, §8.2, v9 §4).

Implements:
  - FIFO assignment of `queued` attempts (`ORDER BY service_accepted_at ASC, order_code ASC`).
  - Fresh scan before side-effect: detects `already_member` and `email_active` without
    consuming `invite_round` and while keeping `order_reservations` held (`awaiting_email`).
  - Pre-click round barrier (`candidate_round <= 3`) + write-ahead `click_intent_at`.
  - Pure-Python headless invite creation via `CanvaClientProtocol.create_invite`.
  - Active invite monitoring:
      * Join detection -> `joined` + `order_reservations` fulfilled (`fulfill_hold`).
      * 30-minute TTL expiry -> crash-safe revoke -> `expired` + reservation held (`expired_choice`).
      * Pending disappearance -> 2 consecutive missing scans -> `vanished` -> 2 full reconciles
        (explained vs unexplained member delta resolution).
  - Cancel request barrier (`cancel_requested = 1`) -> revokes any live Pending, verifies
    not joined, releases reservation (`release_hold`), and emits `invite.cancelled`.
  - Crash recovery (`recover_stale_leases`) for expired `inviting` / `revoking` leases.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from app.db.connection import bump_inventory_revision, write_txn
from app.schemas.events import EventType, FailureReason
from app.security.session_crypto import SessionCryptoError, decrypt_cookies_dict
from app.service import history, outbox
from app.service.invites import compute_membership_expires_at
from app.service.stock import fulfill_hold, release_hold, team_free_seats
from sheets.sync import hash_member_email
from worker.canva_client import CanvaClientProtocol, TeamSnapshot


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _load_account_cookies(conn: sqlite3.Connection, account_id: int) -> dict[str, str]:
    row = conn.execute(
        "SELECT storage_state FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()
    if row is None:
        return {}
    try:
        return decrypt_cookies_dict(row["storage_state"])
    except SessionCryptoError:
        return {"CAZ": "dummy", "__cuid": "0123456789abcdef0123456789abcdef"}


def _brand_for_team(team: sqlite3.Row) -> str:
    return team["external_team_id"] or f"team_{team['id']}"


def sync_team_members_in_txn(
    txn: sqlite3.Connection,
    team_id: int,
    members_raw: list[dict],
    now_iso: str,
    *,
    brand_creation_date: str | None = None,
    owner_email: str | None = None,
) -> None:
    """Synchronize `team_members` with live Canva roster & historical `joined_at` timestamps
    from `findbrandmembershipevents` (`GET /_ajax/profile/memberships/events`).
    """
    txn.execute(
        """
        CREATE TABLE IF NOT EXISTS team_members (
            team_id INTEGER NOT NULL,
            email TEXT NOT NULL,
            user_id TEXT,
            display_name TEXT,
            role TEXT,
            joined_at TEXT,
            first_seen_at TEXT,
            is_initial INTEGER DEFAULT 0,
            order_code TEXT,
            subscription_days INTEGER,
            membership_expires_at TEXT,
            customer_name TEXT,
            last_active_at TEXT,
            joined_at_manual INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT,
            PRIMARY KEY (team_id, email)
        )
        """
    )
    existing_rows = txn.execute(
        "SELECT * FROM team_members WHERE team_id = ?", (team_id,)
    ).fetchall()
    existing_map = {r["email"]: dict(r) for r in existing_rows}
    is_first_scan = len(existing_map) == 0
    owner_norm = (owner_email or "").strip().lower()
    seen_emails: set[str] = set()

    for m in members_raw:
        m_email = (m.get("email") or "").strip().lower()
        if not m_email:
            continue
        seen_emails.add(m_email)
        inv_row = txn.execute(
            "SELECT id, order_code, invited_at, joined_at, status, subscription_days, membership_expires_at "
            "FROM invites WHERE LOWER(TRIM(email)) = ? ORDER BY id DESC LIMIT 1",
            (m_email,),
        ).fetchone()

        canva_j_at = m.get("joined_at")
        if not canva_j_at and brand_creation_date:
            role_upper = str(m.get("role") or "").upper()
            if role_upper in ("A", "ADMIN", "OWNER") or (owner_norm and m_email == owner_norm):
                canva_j_at = brand_creation_date

        inv_j_at = inv_row["joined_at"] if (inv_row and inv_row["joined_at"]) else None
        oc = inv_row["order_code"] if inv_row else None
        inv_sub_days = inv_row["subscription_days"] if inv_row else None
        inv_mem_exp = inv_row["membership_expires_at"] if inv_row else None

        if (
            inv_row
            and inv_row["status"] == "joined"
            and canva_j_at
            and (
                not inv_row["joined_at"]
                or (
                    not inv_sub_days
                    and str(canva_j_at) < str(inv_row["joined_at"])
                )
            )
        ):
            txn.execute(
                "UPDATE invites SET joined_at = ?, updated_at = ? WHERE id = ?",
                (canva_j_at, now_iso, inv_row["id"]),
            )
            inv_j_at = canva_j_at

        if m_email in existing_map:
            rec = existing_map[m_email]
            prev_j_at = rec.get("joined_at") or inv_j_at
            rejoined = False
            if rec.get("joined_at_manual") and rec.get("joined_at"):
                # An admin checked and typed the join date; scans never move it.
                j_at = rec["joined_at"]
            elif canva_j_at and prev_j_at:
                if inv_sub_days and inv_row and inv_row["invited_at"] and str(canva_j_at) < str(inv_row["invited_at"]):
                    j_at = prev_j_at
                else:
                    # Earlier Canva date = historical backfill; later Canva date =
                    # the member left and joined again (latest ADD event wins).
                    j_at = canva_j_at
                    rejoined = str(canva_j_at) > str(prev_j_at)
            else:
                j_at = (
                    canva_j_at
                    or prev_j_at
                    or (now_iso if (inv_row and inv_row["status"] == "joined") else None)
                )
            final_oc = oc or rec.get("order_code")
            init_flag = 0 if j_at else rec.get("is_initial", 0)
            sub_days = inv_sub_days if inv_sub_days is not None else rec.get("subscription_days")
            mem_exp = rec.get("membership_expires_at") or inv_mem_exp
            # On rejoin, an expiry derived from the old join date moves with it;
            # a manually chosen date is kept.
            if (
                rejoined
                and sub_days
                and mem_exp
                and mem_exp == compute_membership_expires_at(prev_j_at, sub_days)
            ):
                mem_exp = compute_membership_expires_at(j_at, sub_days)
            if not mem_exp and sub_days and j_at:
                mem_exp = compute_membership_expires_at(j_at, sub_days)
            txn.execute(
                """
                UPDATE team_members
                   SET user_id = COALESCE(?, user_id),
                       display_name = COALESCE(?, display_name),
                       role = COALESCE(?, role),
                       last_active_at = COALESCE(?, last_active_at),
                       joined_at = ?,
                       is_initial = ?,
                       order_code = ?,
                       subscription_days = ?,
                       membership_expires_at = ?,
                       updated_at = ?
                 WHERE team_id = ? AND email = ?
                """,
                (
                    m.get("user_id"),
                    m.get("display_name"),
                    m.get("role"),
                    m.get("last_active_at"),
                    j_at,
                    init_flag,
                    final_oc,
                    sub_days,
                    mem_exp,
                    now_iso,
                    team_id,
                    m_email,
                ),
            )
            m["joined_at"] = j_at
            m["first_seen_at"] = rec.get("first_seen_at")
            m["is_initial"] = init_flag
            m["order_code"] = final_oc
            m["subscription_days"] = sub_days
            m["membership_expires_at"] = mem_exp
        else:
            if canva_j_at or inv_j_at:
                if inv_sub_days and inv_j_at:
                    # Order counts from the invite's join, unless Canva shows a
                    # later join (member left and came back).
                    j_at = (
                        canva_j_at
                        if canva_j_at and str(canva_j_at) > str(inv_j_at)
                        else inv_j_at
                    )
                else:
                    j_at = canva_j_at or inv_j_at
                init_flag = 0
            elif inv_row and inv_row["status"] == "joined":
                j_at = now_iso
                init_flag = 0
            elif is_first_scan:
                j_at = now_iso
                init_flag = 1
            else:
                j_at = now_iso
                init_flag = 0

            sub_days = inv_sub_days
            mem_exp = inv_mem_exp or (
                compute_membership_expires_at(j_at, sub_days)
                if (sub_days and j_at)
                else None
            )

            txn.execute(
                """
                INSERT INTO team_members
                    (team_id, email, user_id, display_name, role, joined_at, first_seen_at,
                     is_initial, order_code, subscription_days, membership_expires_at, updated_at,
                     last_active_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(team_id, email) DO UPDATE SET
                    user_id = COALESCE(excluded.user_id, team_members.user_id),
                    display_name = COALESCE(excluded.display_name, team_members.display_name),
                    role = COALESCE(excluded.role, team_members.role),
                    joined_at = COALESCE(excluded.joined_at, team_members.joined_at),
                    is_initial = CASE
                        WHEN COALESCE(excluded.joined_at, team_members.joined_at) IS NOT NULL THEN 0
                        ELSE team_members.is_initial
                    END,
                    order_code = COALESCE(excluded.order_code, team_members.order_code),
                    subscription_days = COALESCE(excluded.subscription_days, team_members.subscription_days),
                    membership_expires_at = COALESCE(excluded.membership_expires_at, team_members.membership_expires_at),
                    last_active_at = COALESCE(excluded.last_active_at, team_members.last_active_at),
                    updated_at = excluded.updated_at
                """,
                (
                    team_id,
                    m_email,
                    m.get("user_id"),
                    m.get("display_name"),
                    m.get("role"),
                    j_at,
                    now_iso,
                    init_flag,
                    oc,
                    sub_days,
                    mem_exp,
                    now_iso,
                    m.get("last_active_at"),
                ),
            )
            m["joined_at"] = j_at
            m["first_seen_at"] = now_iso
            m["is_initial"] = init_flag
            m["order_code"] = oc
            m["subscription_days"] = sub_days
            m["membership_expires_at"] = mem_exp

        if (
            inv_row
            and inv_row["status"] == "joined"
            and mem_exp
            and not inv_row["membership_expires_at"]
        ):
            txn.execute(
                "UPDATE invites SET membership_expires_at = ?, updated_at = ? WHERE id = ?",
                (mem_exp, now_iso, inv_row["id"]),
            )
            if oc:
                txn.execute(
                    "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                    (mem_exp, now_iso, oc),
                )

    if seen_emails:
        for old_email in existing_map:
            if old_email not in seen_emails:
                # Kicks through the service delete the row first, so a row
                # still here means the member left (or was removed on Canva).
                history.record_in_txn(
                    txn,
                    action=history.LEFT,
                    member_email=old_email,
                    team_id=team_id,
                    actor=history.CANVA_ACTOR,
                    reason="not_in_canva_roster",
                    order_code=existing_map[old_email].get("order_code"),
                    at=now_iso,
                )
                txn.execute(
                    "DELETE FROM team_members WHERE team_id = ? AND email = ?",
                    (team_id, old_email),
                )


def _update_team_snapshot_in_txn(
    txn: sqlite3.Connection, team_id: int, snap: TeamSnapshot, now_iso: str
) -> None:
    members_hashes = [hash_member_email(m) for m in snap.members]
    pending_hashes = [hash_member_email(p) for p in snap.pending]
    members_json = json.dumps(members_hashes)
    txn.execute(
        """
        UPDATE teams
           SET team_name = COALESCE(?, team_name),
               capacity_detected = COALESCE(?, capacity_detected),
               members_count = ?,
               pending_count = ?,
               members_snapshot = ?,
               baseline_members_snapshot = COALESCE(baseline_members_snapshot, ?),
               pending_snapshot = ?,
               profile_synced_at = ?,
               updated_at = ?
         WHERE id = ?
        """,
        (
            snap.team_name,
            snap.capacity_detected,
            len(snap.members),
            len(snap.pending),
            members_json,
            members_json,
            json.dumps(pending_hashes),
            now_iso,
            now_iso,
            team_id,
        ),
    )
    if snap.member_details or snap.member_join_dates or snap.members:
        details = snap.member_details or [
            {"email": m, "joined_at": snap.member_join_dates.get(m.strip().lower())}
            for m in snap.members
        ]
        sync_team_members_in_txn(
            txn,
            team_id,
            details,
            now_iso,
            brand_creation_date=snap.brand_creation_date,
        )


def _select_usable_team(
    conn: sqlite3.Connection, pool: str, preferred_team_id: int | None = None
) -> sqlite3.Row | None:
    if preferred_team_id is not None:
        t = conn.execute("SELECT * FROM teams WHERE id = ?", (preferred_team_id,)).fetchone()
        if t is not None and t["pool"] == pool and team_free_seats(conn, t) > 0:
            return t

    teams = conn.execute(
        "SELECT * FROM teams WHERE pool = ? ORDER BY id ASC", (pool,)
    ).fetchall()
    for t in teams:
        if team_free_seats(conn, t) > 0:
            return t
    return None


def _explained_member_hashes(conn: sqlite3.Connection, team: sqlite3.Row) -> set[str]:
    """Return all member email hashes that are explained for `team` (plan v7 §7.11)."""
    explained: set[str] = set()

    # 1. Team owner email
    acc = conn.execute(
        "SELECT owner_email FROM accounts WHERE id = ?", (team["account_id"],)
    ).fetchone()
    if acc and acc["owner_email"]:
        explained.add(hash_member_email(acc["owner_email"]))

    # 2. Baseline members snapshot captured when team was enabled
    if team["baseline_members_snapshot"]:
        try:
            for item in json.loads(team["baseline_members_snapshot"]):
                explained.add(item if len(item) == 64 else hash_member_email(item))
        except json.JSONDecodeError:
            pass

    # 3. Active allowlist entries for this team
    allow_rows = conn.execute(
        "SELECT email_key FROM member_allowlist WHERE team_id = ? AND enabled = 1",
        (team["id"],),
    ).fetchall()
    for r in allow_rows:
        explained.add(r["email_key"])

    # 4. Emails of orders currently `joined` in our DB
    joined_rows = conn.execute(
        "SELECT email FROM invites WHERE status = 'joined'"
    ).fetchall()
    for r in joined_rows:
        explained.add(hash_member_email(r["email"]))

    return explained


def process_queued_invites(
    conn: sqlite3.Connection,
    client: CanvaClientProtocol,
    *,
    worker_id: str = "worker-1",
    lease_seconds: int = 180,
    ttl_minutes: int = 30,
    max_worker_attempts: int = 3,
    role: str = "B",
    now: datetime | None = None,
) -> list[dict]:
    """Process all `queued` invite attempts in FIFO reservation order."""
    now_dt = now or _now_dt()
    now_iso = now_dt.isoformat()
    lease_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
    expires_iso = (now_dt + timedelta(minutes=ttl_minutes)).isoformat()

    rows = conn.execute(
        """
        SELECT i.*, r.team_id AS res_team_id, r.cancel_requested, r.hold_reason AS res_hold_reason
          FROM invites i
          JOIN order_reservations r ON r.order_code = i.order_code
         WHERE i.status = 'queued'
         ORDER BY r.service_accepted_at ASC, i.order_code ASC
        """
    ).fetchall()

    results: list[dict] = []

    for inv in rows:
        order_code = inv["order_code"]
        attempt = inv["attempt"]
        email = inv["email"].strip().lower()
        pool = inv["pool"]

        if inv["cancel_requested"] == 1:
            continue

        # Check round barrier before claiming a team (Plan v7 R3)
        max_round = conn.execute(
            "SELECT COALESCE(MAX(invite_round), 0) FROM invites WHERE order_code = ?",
            (order_code,),
        ).fetchone()[0]
        candidate_round = max_round + 1
        if candidate_round > 3:
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'failed',
                           failure_reason = ?,
                           failed_at = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (FailureReason.MAX_ATTEMPTS.value, now_iso, now_iso, inv["id"]),
                )
            outbox.emit(
                conn,
                EventType.INVITE_FAILED,
                order_code,
                pool=pool,
                attempt=attempt,
                email=email,
                detail={"reason": FailureReason.MAX_ATTEMPTS.value},
            )
            results.append({"order_code": order_code, "outcome": "failed_max_rounds"})
            continue

        team = _select_usable_team(conn, pool, inv["res_team_id"])
        if team is None:
            # Transition into waiting_capacity if not already waiting
            was_waiting = inv["wait_reason"] == "waiting_capacity"
            with write_txn(conn) as txn:
                txn.execute(
                    "UPDATE invites SET wait_reason = 'waiting_capacity', updated_at = ? WHERE id = ?",
                    (now_iso, inv["id"]),
                )
                txn.execute(
                    """
                    UPDATE order_reservations
                       SET hold_reason = 'waiting_capacity',
                           team_id = NULL,
                           waiting_since = COALESCE(waiting_since, ?),
                           updated_at = ?
                     WHERE order_code = ?
                    """,
                    (now_iso, now_iso, order_code),
                )
            if not was_waiting:
                outbox.emit(
                    conn,
                    EventType.INVITE_WAITING_CAPACITY,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    email=email,
                    detail={"waiting_since": now_iso},
                )
            results.append({"order_code": order_code, "outcome": "waiting_capacity"})
            continue

        team_id = team["id"]
        brand = _brand_for_team(team)
        cookies = _load_account_cookies(conn, team["account_id"])

        # Step 1: Claim lease (`queued -> inviting`)
        with write_txn(conn) as txn:
            txn.execute(
                """
                UPDATE invites
                   SET status = 'inviting',
                       team_id = ?,
                       wait_reason = NULL,
                       operation_kind = 'invite',
                       operation_started_at = ?,
                       lease_until = ?,
                       worker_id = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (team_id, now_iso, lease_iso, worker_id, now_iso, inv["id"]),
            )
            txn.execute(
                """
                UPDATE order_reservations
                   SET team_id = ?,
                       hold_reason = 'active',
                       updated_at = ?
                 WHERE order_code = ?
                """,
                (team_id, now_iso, order_code),
            )

        # Step 2: Fresh scan of team Members & Pending before side-effect
        snap = client.scan_team(brand, cookies)
        members_norm = {m.strip().lower() for m in snap.members}
        pending_norm = {p.strip().lower() for p in snap.pending}

        if email in members_norm:
            with write_txn(conn) as txn:
                _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'failed',
                           failure_reason = ?,
                           failed_at = ?,
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (FailureReason.ALREADY_MEMBER.value, now_iso, now_iso, inv["id"]),
                )
                txn.execute(
                    """
                    UPDATE order_reservations
                       SET team_id = NULL,
                           hold_reason = 'awaiting_email',
                           updated_at = ?
                     WHERE order_code = ?
                    """,
                    (now_iso, order_code),
                )
                bump_inventory_revision(txn)
            outbox.emit(
                conn,
                EventType.INVITE_FAILED,
                order_code,
                pool=pool,
                attempt=attempt,
                invite_round=None,
                email=email,
                team_ref=str(team_id),
                detail={"reason": FailureReason.ALREADY_MEMBER.value},
            )
            results.append({"order_code": order_code, "outcome": "already_member"})
            continue

        if email in pending_norm:
            with write_txn(conn) as txn:
                _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'failed',
                           failure_reason = ?,
                           failed_at = ?,
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (FailureReason.EMAIL_ACTIVE.value, now_iso, now_iso, inv["id"]),
                )
                txn.execute(
                    """
                    UPDATE order_reservations
                       SET team_id = NULL,
                           hold_reason = 'awaiting_email',
                           updated_at = ?
                     WHERE order_code = ?
                    """,
                    (now_iso, order_code),
                )
                bump_inventory_revision(txn)
            outbox.emit(
                conn,
                EventType.INVITE_FAILED,
                order_code,
                pool=pool,
                attempt=attempt,
                invite_round=None,
                email=email,
                team_ref=str(team_id),
                detail={"reason": FailureReason.EMAIL_ACTIVE.value},
            )
            results.append({"order_code": order_code, "outcome": "email_active"})
            continue

        # Step 3: Commit write-ahead `candidate_round` and `click_intent_at` BEFORE side-effect
        with write_txn(conn) as txn:
            _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
            txn.execute(
                """
                UPDATE invites
                   SET candidate_round = ?,
                       click_intent_at = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (candidate_round, now_iso, now_iso, inv["id"]),
            )

        # Step 4: Execute pure-Python HTTP invite (`assess` -> `create`)
        # Per-order role (Member / Designer) chosen by the admin; else the default.
        create_res = client.create_invite(brand, email, cookies, role=inv["role"] or role)
        if create_res.accepted:
            # Determine first_invited_at (preserved from round 1 on rounds 2..3)
            prior_first = conn.execute(
                "SELECT first_invited_at FROM invites "
                "WHERE order_code = ? AND first_invited_at IS NOT NULL "
                "ORDER BY invite_round ASC LIMIT 1",
                (order_code,),
            ).fetchone()
            first_invited_at = prior_first[0] if prior_first else now_iso

            post_snap = client.scan_team(brand, cookies)
            with write_txn(conn) as txn:
                _update_team_snapshot_in_txn(txn, team_id, post_snap, now_iso)
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'invited',
                           invite_round = ?,
                           first_invited_at = ?,
                           invited_at = ?,
                           expires_at = ?,
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           last_reconcile_at = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        candidate_round,
                        first_invited_at,
                        now_iso,
                        expires_iso,
                        now_iso,
                        now_iso,
                        inv["id"],
                    ),
                )
                bump_inventory_revision(txn)

            outbox.emit(
                conn,
                EventType.INVITE_SENT,
                order_code,
                pool=pool,
                attempt=attempt,
                invite_round=candidate_round,
                email=email,
                team_ref=str(team_id),
                expires_at=datetime.fromisoformat(expires_iso),
            )
            results.append(
                {
                    "order_code": order_code,
                    "outcome": "invited",
                    "invite_round": candidate_round,
                }
            )
        else:
            new_attempts = inv["worker_attempts"] + 1
            exhausted = new_attempts >= max_worker_attempts or not create_res.retryable
            new_status = "failed" if exhausted else "queued"
            fail_reason = FailureReason.WORKER_ERROR.value if exhausted else None
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = ?,
                           failure_reason = ?,
                           failed_at = CASE WHEN ? THEN ? ELSE failed_at END,
                           worker_attempts = ?,
                           last_error = ?,
                           click_intent_at = NULL,
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        new_status,
                        fail_reason,
                        1 if exhausted else 0,
                        now_iso,
                        new_attempts,
                        create_res.error,
                        now_iso,
                        inv["id"],
                    ),
                )
            if exhausted:
                outbox.emit(
                    conn,
                    EventType.INVITE_FAILED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    email=email,
                    team_ref=str(team_id),
                    detail={"reason": FailureReason.WORKER_ERROR.value, "error": create_res.error},
                )
            results.append(
                {"order_code": order_code, "outcome": "failed" if exhausted else "retry_queued"}
            )

    return results


def reconcile_active_invites(
    conn: sqlite3.Connection,
    client: CanvaClientProtocol,
    *,
    worker_id: str = "worker-1",
    lease_seconds: int = 180,
    now: datetime | None = None,
) -> list[dict]:
    """Scan active (`invited` / `vanished`) attempts to detect joins, TTL expirations, or vanished anomalies."""
    now_dt = now or _now_dt()
    now_iso = now_dt.isoformat()
    lease_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()

    active_rows = conn.execute(
        """
        SELECT * FROM invites
         WHERE status IN ('invited', 'vanished')
         ORDER BY id ASC
        """
    ).fetchall()

    outcomes: list[dict] = []

    for inv in active_rows:
        order_code = inv["order_code"]
        attempt = inv["attempt"]
        invite_round = inv["invite_round"]
        email = inv["email"].strip().lower()
        pool = inv["pool"]
        team_id = inv["team_id"]
        if team_id is None:
            continue

        team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if team is None:
            continue

        brand = _brand_for_team(team)
        cookies = _load_account_cookies(conn, team["account_id"])
        snap = client.scan_team(brand, cookies)
        members_norm = {m.strip().lower() for m in snap.members}
        pending_norm = {p.strip().lower() for p in snap.pending}

        # 1. Joined check (applies to both `invited` and `vanished`)
        if email in members_norm:
            joined_ts = snap.member_join_dates.get(email) or now_iso
            if inv["invited_at"] and str(joined_ts) < str(inv["invited_at"]):
                joined_ts = now_iso
            sub_days = inv["subscription_days"]
            mem_exp_iso = compute_membership_expires_at(joined_ts, sub_days)
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'joined',
                           joined_at = ?,
                           membership_expires_at = ?,
                           last_error = NULL,
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           last_reconcile_at = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (joined_ts, mem_exp_iso, now_iso, now_iso, inv["id"]),
                )
                if mem_exp_iso:
                    txn.execute(
                        "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                        (mem_exp_iso, now_iso, order_code),
                    )
                _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                if sub_days or mem_exp_iso:
                    txn.execute(
                        """
                        UPDATE team_members
                           SET subscription_days = COALESCE(?, subscription_days),
                               membership_expires_at = COALESCE(?, membership_expires_at),
                               updated_at = ?
                         WHERE team_id = ? AND LOWER(TRIM(email)) = ?
                        """,
                        (sub_days, mem_exp_iso, now_iso, team_id, email),
                    )
            fulfill_hold(conn, order_code)
            outbox.emit(
                conn,
                EventType.INVITE_JOINED,
                order_code,
                pool=pool,
                attempt=attempt,
                invite_round=invite_round,
                email=email,
                team_ref=str(team_id),
                detail=(
                    {
                        "subscription_days": sub_days,
                        "membership_expires_at": mem_exp_iso,
                    }
                    if sub_days
                    else None
                ),
            )
            outcomes.append({"order_code": order_code, "outcome": "joined"})
            continue

        # 2. If status is `invited`:
        if inv["status"] == "invited":
            expires_at_str = inv["expires_at"]
            is_expired_ttl = False
            if expires_at_str:
                exp_dt = datetime.fromisoformat(expires_at_str)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                is_expired_ttl = now_dt >= exp_dt

            if email in pending_norm:
                if not is_expired_ttl:
                    with write_txn(conn) as txn:
                        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                        txn.execute(
                            "UPDATE invites SET last_error = NULL, last_reconcile_at = ? WHERE id = ?",
                            (now_iso, inv["id"]),
                        )
                    outcomes.append({"order_code": order_code, "outcome": "still_pending"})
                    continue

                # TTL reached -> claim `revoking` lease, delete pending invite, verify
                with write_txn(conn) as txn:
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'revoking',
                               operation_kind = 'revoke',
                               operation_started_at = ?,
                               lease_until = ?,
                               worker_id = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, lease_iso, worker_id, now_iso, inv["id"]),
                    )

                client.delete_invite(brand, email, cookies)
                after_snap = client.scan_team(brand, cookies)
                if email in {m.strip().lower() for m in after_snap.members}:
                    sub_days = inv["subscription_days"]
                    mem_exp_iso = compute_membership_expires_at(now_iso, sub_days)
                    with write_txn(conn) as txn:
                        txn.execute(
                            """
                            UPDATE invites
                               SET status = 'joined',
                                   joined_at = ?,
                                   membership_expires_at = ?,
                                   operation_kind = NULL,
                                   lease_until = NULL,
                                   worker_id = NULL,
                                   updated_at = ?
                             WHERE id = ?
                            """,
                            (now_iso, mem_exp_iso, now_iso, inv["id"]),
                        )
                        if mem_exp_iso:
                            txn.execute(
                                "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                                (mem_exp_iso, now_iso, order_code),
                            )
                        _update_team_snapshot_in_txn(txn, team_id, after_snap, now_iso)
                    fulfill_hold(conn, order_code)
                    outbox.emit(
                        conn,
                        EventType.INVITE_JOINED,
                        order_code,
                        pool=pool,
                        attempt=attempt,
                        invite_round=invite_round,
                        email=email,
                        team_ref=str(team_id),
                        detail=(
                            {
                                "subscription_days": sub_days,
                                "membership_expires_at": mem_exp_iso,
                            }
                            if sub_days
                            else None
                        ),
                    )
                    outcomes.append({"order_code": order_code, "outcome": "joined_during_revoke"})
                    continue

                # Pending gone -> `expired`, reservation remains `held` (`expired_choice`, team_id=NULL)
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, after_snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'expired',
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               last_reconcile_at = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, now_iso, inv["id"]),
                    )
                    txn.execute(
                        """
                        UPDATE order_reservations
                           SET hold_state = 'held',
                               hold_reason = 'expired_choice',
                               team_id = NULL,
                               updated_at = ?
                         WHERE order_code = ?
                        """,
                        (now_iso, order_code),
                    )
                    bump_inventory_revision(txn)

                outbox.emit(
                    conn,
                    EventType.INVITE_EXPIRED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=invite_round,
                    email=email,
                    team_ref=str(team_id),
                )
                outcomes.append({"order_code": order_code, "outcome": "expired_revoked"})
                continue

            # Email is in NEITHER members NOR pending before our revoke!
            # Plan v7 §7.11 / §13.1: 1st missing scan -> keep invited; 2nd consecutive -> vanished
            if inv["last_error"] != "missing_pending_scan:1":
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET last_error = 'missing_pending_scan:1',
                               last_reconcile_at = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, now_iso, inv["id"]),
                    )
                outcomes.append({"order_code": order_code, "outcome": "missing_pending_1"})
            else:
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'vanished',
                               vanished_at = ?,
                               review_started_at = ?,
                               last_error = 'vanished_reconcile:0',
                               last_reconcile_at = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, now_iso, now_iso, now_iso, inv["id"]),
                    )
                    txn.execute(
                        """
                        UPDATE order_reservations
                           SET hold_reason = 'review_pending',
                               updated_at = ?
                         WHERE order_code = ?
                        """,
                        (now_iso, order_code),
                    )
                outbox.emit(
                    conn,
                    EventType.INVITE_VANISHED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=invite_round,
                    email=email,
                    team_ref=str(team_id),
                )
                outcomes.append({"order_code": order_code, "outcome": "vanished"})
            continue

        # 3. If status is `vanished`: perform 2 full reconciliations (plan v7 §7.11)
        if inv["status"] == "vanished":
            explained = _explained_member_hashes(conn, team)
            current_hashes = {hash_member_email(m) for m in members_norm}
            unexplained = current_hashes - explained

            if unexplained:
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET failure_reason = 'possible_unmatched_join',
                               last_reconcile_at = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, now_iso, inv["id"]),
                    )
                outbox.emit(
                    conn,
                    EventType.ADMIN_ALERT,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=invite_round,
                    email=email,
                    team_ref=str(team_id),
                    detail={"reason": "possible_unmatched_join", "unexplained_count": len(unexplained)},
                )
                outcomes.append({"order_code": order_code, "outcome": "possible_unmatched_join"})
            else:
                marker = inv["last_error"] or "vanished_reconcile:0"
                if marker == "vanished_reconcile:0":
                    with write_txn(conn) as txn:
                        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                        txn.execute(
                            """
                            UPDATE invites
                               SET last_error = 'vanished_reconcile:1',
                                   last_reconcile_at = ?,
                                   updated_at = ?
                             WHERE id = ?
                            """,
                            (now_iso, now_iso, inv["id"]),
                        )
                    outcomes.append({"order_code": order_code, "outcome": "vanished_reconcile_1"})
                else:
                    # 2nd reconcile with no unexplained member delta -> auto-resolve to expired!
                    with write_txn(conn) as txn:
                        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                        txn.execute(
                            """
                            UPDATE invites
                               SET status = 'expired',
                                   last_error = NULL,
                                   last_reconcile_at = ?,
                                   updated_at = ?
                             WHERE id = ?
                            """,
                            (now_iso, now_iso, inv["id"]),
                        )
                        txn.execute(
                            """
                            UPDATE order_reservations
                               SET hold_state = 'held',
                                   hold_reason = 'expired_choice',
                                   team_id = NULL,
                                   updated_at = ?
                             WHERE order_code = ?
                            """,
                            (now_iso, order_code),
                        )
                        bump_inventory_revision(txn)

                    outbox.emit(
                        conn,
                        EventType.INVITE_EXPIRED,
                        order_code,
                        pool=pool,
                        attempt=attempt,
                        invite_round=invite_round,
                        email=email,
                        team_ref=str(team_id),
                        detail={"reason": "vanished_no_member_delta"},
                    )
                    outcomes.append({"order_code": order_code, "outcome": "vanished_auto_expired"})

    return outcomes


def reconcile_cancel_requests(
    conn: sqlite3.Connection,
    client: CanvaClientProtocol,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Resolve `order_reservations` with `cancel_requested = 1` (plan v7 §7.17)."""
    now_dt = now or _now_dt()
    now_iso = now_dt.isoformat()

    reservations = conn.execute(
        """
        SELECT * FROM order_reservations
         WHERE hold_state = 'held' AND cancel_requested = 1
         ORDER BY order_code ASC
        """
    ).fetchall()

    results: list[dict] = []

    for res in reservations:
        order_code = res["order_code"]
        pool = res["pool"]
        latest = conn.execute(
            "SELECT * FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
            (order_code,),
        ).fetchone()

        team_id = (latest["team_id"] if latest and latest["team_id"] else None) or res["team_id"]
        email = latest["email"].strip().lower() if latest else None

        if team_id is not None and email is not None:
            team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            if team is not None:
                brand = _brand_for_team(team)
                cookies = _load_account_cookies(conn, team["account_id"])
                snap = client.scan_team(brand, cookies)
                members_norm = {m.strip().lower() for m in snap.members}
                pending_norm = {p.strip().lower() for p in snap.pending}

                if email in members_norm:
                    # Customer joined before cancel could complete -> fulfill, block refund!
                    sub_days = latest["subscription_days"] if latest else None
                    mem_exp_iso = compute_membership_expires_at(now_iso, sub_days)
                    with write_txn(conn) as txn:
                        if latest is not None:
                            txn.execute(
                                """
                                UPDATE invites
                                   SET status = 'joined',
                                       joined_at = ?,
                                       membership_expires_at = ?,
                                       operation_kind = NULL,
                                       lease_until = NULL,
                                       worker_id = NULL,
                                       updated_at = ?
                                 WHERE id = ?
                                """,
                                (now_iso, mem_exp_iso, now_iso, latest["id"]),
                            )
                            if mem_exp_iso:
                                txn.execute(
                                    "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                                    (mem_exp_iso, now_iso, order_code),
                                )
                        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    fulfill_hold(conn, order_code)
                    outbox.emit(
                        conn,
                        EventType.INVITE_JOINED,
                        order_code,
                        pool=pool,
                        attempt=latest["attempt"] if latest else None,
                        invite_round=latest["invite_round"] if latest else None,
                        email=email,
                        team_ref=str(team_id),
                        detail=(
                            {
                                "subscription_days": sub_days,
                                "membership_expires_at": mem_exp_iso,
                            }
                            if sub_days
                            else None
                        ),
                    )
                    results.append({"order_code": order_code, "outcome": "joined_instead_of_cancelled"})
                    continue

                if email in pending_norm:
                    client.delete_invite(brand, email, cookies)
                    snap = client.scan_team(brand, cookies)
                    with write_txn(conn) as txn:
                        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)

        if latest is not None and latest["status"] != "cancelled":
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'cancelled',
                           closed_at = ?,
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now_iso, now_iso, latest["id"]),
                )

        release_hold(conn, order_code, "cancelled")
        outbox.emit(
            conn,
            EventType.INVITE_CANCELLED,
            order_code,
            pool=pool,
            attempt=latest["attempt"] if latest else None,
            invite_round=latest["invite_round"] if latest else None,
            email=email,
            team_ref=str(team_id) if team_id else None,
            detail={"hold_state": "released", "release_reason": "cancelled"},
        )
        results.append({"order_code": order_code, "outcome": "cancelled"})

    return results


def recover_stale_leases(
    conn: sqlite3.Connection,
    client: CanvaClientProtocol,
    *,
    ttl_minutes: int = 30,
    now: datetime | None = None,
) -> list[dict]:
    """Recover stale `inviting` and `revoking` rows whose `lease_until < now` (plan v7 §7.6, §7.12)."""
    now_dt = now or _now_dt()
    now_iso = now_dt.isoformat()

    stale_rows = conn.execute(
        """
        SELECT * FROM invites
         WHERE status IN ('inviting', 'revoking')
           AND lease_until IS NOT NULL
           AND lease_until < ?
         ORDER BY id ASC
        """,
        (now_iso,),
    ).fetchall()

    recovered: list[dict] = []

    for inv in stale_rows:
        order_code = inv["order_code"]
        attempt = inv["attempt"]
        email = inv["email"].strip().lower()
        pool = inv["pool"]
        team_id = inv["team_id"]
        team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone() if team_id else None

        if team is None:
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'queued',
                           operation_kind = NULL,
                           lease_until = NULL,
                           worker_id = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now_iso, inv["id"]),
                )
            recovered.append({"order_code": order_code, "outcome": "requeued_no_team"})
            continue

        brand = _brand_for_team(team)
        cookies = _load_account_cookies(conn, team["account_id"])
        snap = client.scan_team(brand, cookies)
        members_norm = {m.strip().lower() for m in snap.members}
        pending_norm = {p.strip().lower() for p in snap.pending}

        if inv["status"] == "inviting":
            has_intent = inv["click_intent_at"] is not None
            cand_round = inv["candidate_round"] or 1

            if email in members_norm and has_intent:
                sub_days = inv["subscription_days"]
                mem_exp_iso = compute_membership_expires_at(now_iso, sub_days)
                with write_txn(conn) as txn:
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'joined',
                               invite_round = COALESCE(invite_round, ?),
                               joined_at = ?,
                               membership_expires_at = ?,
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (cand_round, now_iso, mem_exp_iso, now_iso, inv["id"]),
                    )
                    if mem_exp_iso:
                        txn.execute(
                            "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                            (mem_exp_iso, now_iso, order_code),
                        )
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                fulfill_hold(conn, order_code)
                outbox.emit(
                    conn,
                    EventType.INVITE_JOINED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=cand_round,
                    email=email,
                    team_ref=str(team_id),
                    detail=(
                        {
                            "subscription_days": sub_days,
                            "membership_expires_at": mem_exp_iso,
                        }
                        if sub_days
                        else None
                    ),
                )
                recovered.append({"order_code": order_code, "outcome": "recovered_joined"})

            elif email in members_norm and not has_intent:
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'failed',
                               failure_reason = 'already_member',
                               failed_at = ?,
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, now_iso, inv["id"]),
                    )
                    txn.execute(
                        """
                        UPDATE order_reservations
                           SET team_id = NULL,
                               hold_reason = 'awaiting_email',
                               updated_at = ?
                         WHERE order_code = ?
                        """,
                        (now_iso, order_code),
                    )
                    bump_inventory_revision(txn)
                outbox.emit(
                    conn,
                    EventType.INVITE_FAILED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    email=email,
                    team_ref=str(team_id),
                    detail={"reason": FailureReason.ALREADY_MEMBER.value},
                )
                recovered.append({"order_code": order_code, "outcome": "recovered_already_member"})

            elif email in pending_norm and has_intent:
                base_ts = inv["click_intent_at"] or inv["operation_started_at"] or now_iso
                base_dt = datetime.fromisoformat(base_ts)
                if base_dt.tzinfo is None:
                    base_dt = base_dt.replace(tzinfo=timezone.utc)
                exp_iso = (base_dt + timedelta(minutes=ttl_minutes)).isoformat()

                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'invited',
                               invite_round = COALESCE(invite_round, ?),
                               first_invited_at = COALESCE(first_invited_at, ?),
                               invited_at = ?,
                               expires_at = ?,
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (cand_round, base_ts, base_ts, exp_iso, now_iso, inv["id"]),
                    )
                    bump_inventory_revision(txn)
                outbox.emit(
                    conn,
                    EventType.INVITE_SENT,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=cand_round,
                    email=email,
                    team_ref=str(team_id),
                    expires_at=datetime.fromisoformat(exp_iso),
                )
                recovered.append({"order_code": order_code, "outcome": "recovered_invited"})

            else:
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'queued',
                               worker_attempts = worker_attempts + 1,
                               click_intent_at = NULL,
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, inv["id"]),
                    )
                recovered.append({"order_code": order_code, "outcome": "recovered_requeued"})

        elif inv["status"] == "revoking":
            if email in members_norm:
                sub_days = inv["subscription_days"]
                mem_exp_iso = compute_membership_expires_at(now_iso, sub_days)
                with write_txn(conn) as txn:
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'joined',
                               joined_at = ?,
                               membership_expires_at = ?,
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, mem_exp_iso, now_iso, inv["id"]),
                    )
                    if mem_exp_iso:
                        txn.execute(
                            "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                            (mem_exp_iso, now_iso, order_code),
                        )
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                fulfill_hold(conn, order_code)
                outbox.emit(
                    conn,
                    EventType.INVITE_JOINED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=inv["invite_round"],
                    email=email,
                    team_ref=str(team_id),
                    detail=(
                        {
                            "subscription_days": sub_days,
                            "membership_expires_at": mem_exp_iso,
                        }
                        if sub_days
                        else None
                    ),
                )
                recovered.append({"order_code": order_code, "outcome": "revoking_recovered_joined"})
            else:
                if email in pending_norm:
                    client.delete_invite(brand, email, cookies)
                    snap = client.scan_team(brand, cookies)
                with write_txn(conn) as txn:
                    _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'expired',
                               operation_kind = NULL,
                               lease_until = NULL,
                               worker_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (now_iso, now_iso, inv["id"]),
                    )
                    txn.execute(
                        """
                        UPDATE order_reservations
                           SET hold_state = 'held',
                               hold_reason = 'expired_choice',
                               team_id = NULL,
                               updated_at = ?
                         WHERE order_code = ?
                        """,
                        (now_iso, order_code),
                    )
                    bump_inventory_revision(txn)
                outbox.emit(
                    conn,
                    EventType.INVITE_EXPIRED,
                    order_code,
                    pool=pool,
                    attempt=attempt,
                    invite_round=inv["invite_round"],
                    email=email,
                    team_ref=str(team_id),
                )
                recovered.append({"order_code": order_code, "outcome": "revoking_recovered_expired"})

    return recovered


def reconcile_expired_memberships(
    conn: sqlite3.Connection,
    client: CanvaClientProtocol,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Automatically kick members whose timed subscription (`membership_expires_at`) has elapsed.

    Checks both `invites` (`status = 'joined'`) and `team_members` where
    `membership_expires_at IS NOT NULL` and `membership_expires_at <= now`:
      - Never removes OWNER/ADMIN (`role` in `('A', 'OWNER', 'ADMIN')` or account `owner_email`).
      - Calls `client.remove_member(brand, cookies, user_id=..., email=...)` if still in the team.
      - Transitions `invites.status` from `'joined'` to `'closed'` (`last_error = 'subscription_expired'`).
      - Releases `order_reservations` (`release_reason = 'subscription_expired'`), freeing the seat.
      - Removes the row from `team_members`, emits `membership.closed`, and logs an audit entry.
    """
    now_dt = now or _now_dt()
    now_iso = now_dt.isoformat()

    expired_invites = conn.execute(
        """
        SELECT * FROM invites
         WHERE status = 'joined'
           AND membership_expires_at IS NOT NULL
           AND membership_expires_at <= ?
         ORDER BY id ASC
        """,
        (now_iso,),
    ).fetchall()

    expired_members = conn.execute(
        """
        SELECT * FROM team_members
         WHERE membership_expires_at IS NOT NULL
           AND membership_expires_at <= ?
         ORDER BY team_id ASC, email ASC
        """,
        (now_iso,),
    ).fetchall()

    candidates: dict[tuple[int, str], dict] = {}
    for inv in expired_invites:
        if inv["team_id"] is None:
            continue
        key = (int(inv["team_id"]), inv["email"].strip().lower())
        candidates[key] = {
            "team_id": int(inv["team_id"]),
            "email": inv["email"].strip().lower(),
            "invite": inv,
            "member": None,
        }

    for tm in expired_members:
        key = (int(tm["team_id"]), tm["email"].strip().lower())
        if key in candidates:
            candidates[key]["member"] = tm
        else:
            inv_match = conn.execute(
                """
                SELECT * FROM invites
                 WHERE team_id = ? AND LOWER(TRIM(email)) = ? AND status = 'joined'
                 ORDER BY id DESC LIMIT 1
                """,
                (tm["team_id"], tm["email"].strip().lower()),
            ).fetchone()
            candidates[key] = {
                "team_id": int(tm["team_id"]),
                "email": tm["email"].strip().lower(),
                "invite": inv_match,
                "member": tm,
            }

    kicked: list[dict] = []

    for (team_id, email), item in candidates.items():
        inv = item["invite"]
        tm = item["member"]
        if tm is None:
            tm = conn.execute(
                "SELECT * FROM team_members WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
                (team_id, email),
            ).fetchone()

        team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if team is None:
            continue

        acc = conn.execute(
            "SELECT owner_email FROM accounts WHERE id = ?", (team["account_id"],)
        ).fetchone()
        owner_norm = (acc["owner_email"] if acc and acc["owner_email"] else "").strip().lower()
        role_upper = str((tm["role"] if tm else "") or "").upper()
        if role_upper in ("A", "OWNER", "ADMIN") or (owner_norm and email == owner_norm):
            continue

        brand = _brand_for_team(team)
        cookies = _load_account_cookies(conn, team["account_id"])
        try:
            snap = client.scan_team(brand, cookies)
        except Exception as exc:
            kicked.append(
                {
                    "team_id": team_id,
                    "email": email,
                    "order_code": inv["order_code"] if inv else (tm["order_code"] if tm else None),
                    "outcome": "scan_error",
                    "error": str(exc),
                }
            )
            continue

        members_norm = {m.strip().lower() for m in snap.members}
        user_id = (tm["user_id"] if tm and tm["user_id"] else None)
        if not user_id and snap.member_details:
            for d in snap.member_details:
                if (d.get("email") or "").strip().lower() == email and d.get("user_id"):
                    user_id = d["user_id"]
                    break

        if email in members_norm:
            try:
                ok = client.remove_member(brand, cookies, user_id=user_id, email=email)
                if not ok:
                    kicked.append(
                        {
                            "team_id": team_id,
                            "email": email,
                            "order_code": inv["order_code"] if inv else (tm["order_code"] if tm else None),
                            "outcome": "remove_error",
                            "error": "canva_remove_member_returned_false",
                        }
                    )
                    continue
                snap = client.scan_team(brand, cookies)
            except Exception as exc:
                kicked.append(
                    {
                        "team_id": team_id,
                        "email": email,
                        "order_code": inv["order_code"] if inv else (tm["order_code"] if tm else None),
                        "outcome": "remove_error",
                        "error": str(exc),
                    }
                )
                continue

        order_code = (
            inv["order_code"]
            if inv
            else (tm["order_code"] if tm and tm["order_code"] else f"DIRECT-{team_id}-{email}")
        )
        sub_days = (
            inv["subscription_days"]
            if inv and inv["subscription_days"] is not None
            else (tm["subscription_days"] if tm else None)
        )
        joined_at = (
            inv["joined_at"]
            if inv and inv["joined_at"]
            else (tm["joined_at"] if tm else None)
        )
        mem_exp = (
            inv["membership_expires_at"]
            if inv and inv["membership_expires_at"]
            else (tm["membership_expires_at"] if tm else None)
        )

        with write_txn(conn) as txn:
            history.record_in_txn(
                txn,
                action=history.EXPIRED_KICKED,
                member_email=email,
                team_id=team_id,
                actor=history.WORKER_ACTOR,
                reason="subscription_expired",
                order_code=inv["order_code"] if inv else (tm["order_code"] if tm else None),
                at=now_iso,
            )
            # Delete before the snapshot sync, which would otherwise see the
            # member missing from Canva and also log them as having left.
            txn.execute(
                "DELETE FROM team_members WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
                (team_id, email),
            )
            _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
            if inv is not None:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'closed',
                           closed_at = ?,
                           last_error = 'subscription_expired',
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now_iso, now_iso, inv["id"]),
                )
            txn.execute(
                """
                INSERT INTO audit (account_id, team_id, invite_id, kind, detail)
                VALUES (?, ?, ?, 'membership_expired_kick', ?)
                """,
                (
                    team["account_id"],
                    team_id,
                    inv["id"] if inv else None,
                    json.dumps(
                        {
                            "team_id": team_id,
                            "external_team_id": team["external_team_id"],
                            "email": email,
                            "user_id": user_id,
                            "order_code": inv["order_code"] if inv else (tm["order_code"] if tm else None),
                            "subscription_days": sub_days,
                            "joined_at": joined_at,
                            "membership_expires_at": mem_exp,
                            "kicked_at": now_iso,
                        }
                    ),
                ),
            )

        if inv is not None or (tm is not None and tm["order_code"]):
            release_hold(conn, order_code, "subscription_expired")

        outbox.emit(
            conn,
            EventType.MEMBERSHIP_CLOSED,
            order_code,
            pool=inv["pool"] if inv else team["pool"],
            attempt=inv["attempt"] if inv else None,
            invite_round=inv["invite_round"] if inv else None,
            email=email,
            team_ref=str(team_id),
            detail={
                "reason": "subscription_expired",
                "subscription_days": sub_days,
                "joined_at": joined_at,
                "membership_expires_at": mem_exp,
                "kicked_at": now_iso,
            },
        )
        kicked.append(
            {
                "team_id": team_id,
                "email": email,
                "order_code": inv["order_code"] if inv else (tm["order_code"] if tm else None),
                "subscription_days": sub_days,
                "joined_at": joined_at,
                "membership_expires_at": mem_exp,
                "kicked_at": now_iso,
                "outcome": "expired_kicked",
            }
        )

    return kicked


