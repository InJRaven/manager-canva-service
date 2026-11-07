"""Team live-scanning, roster caching, and email-masking helpers for the Headless Canva API (`/v1`)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from app.db.connection import bump_inventory_revision, write_txn
from app.service import history
from app.service.invites import compute_membership_expires_at
from app.service.stock import fulfill_hold

# In-memory cache of live team rosters (team_id -> {"members": [...], "pending": [...], "synced_at": ...})
_TEAM_ROSTER_CACHE: dict[int, dict[str, Any]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def mask_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return email
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


def get_cached_roster(team_id: int) -> dict[str, Any] | None:
    return _TEAM_ROSTER_CACHE.get(team_id)


def _scan_and_cache_team(conn: sqlite3.Connection, team_row: sqlite3.Row) -> dict[str, Any]:
    """Fetch live brand info, full member roster (with historical `joined_at` from
    `findbrandmembershipevents`), and pending invitations from Canva and update DB + cache.
    """
    from worker.canva_client import TeamSnapshot
    from worker.reconcile import (
        _load_account_cookies,
        _update_team_snapshot_in_txn,
        sync_team_members_in_txn,
    )
    import invite_lib

    team_id = int(team_row["id"])
    brand = team_row["external_team_id"]
    if not brand:
        return {"members": [], "pending": [], "synced_at": None}

    acc_id = int(team_row["account_id"])
    cookies = _load_account_cookies(conn, acc_id)
    acc_row = conn.execute(
        "SELECT owner_email FROM accounts WHERE id = ?", (acc_id,)
    ).fetchone()
    owner_email = acc_row["owner_email"] if acc_row else None

    info = invite_lib.brand_info(brand, cookies)
    members_raw = invite_lib.members(brand, cookies)
    pending_raw = invite_lib.pending(brand, cookies)
    brand_created = info.get("creation_date")

    member_emails = [
        (m.get("email") or "").strip().lower() for m in members_raw if m.get("email")
    ]
    canva_join_by_email = {
        (m.get("email") or "").strip().lower(): m["joined_at"]
        for m in members_raw
        if m.get("email") and m.get("joined_at")
    }
    pending_emails = [
        (p.get("email") or "").strip().lower() for p in pending_raw if p.get("email")
    ]
    cap = info.get("max_capacity")
    snap = TeamSnapshot(
        members=member_emails,
        pending=pending_emails,
        capacity_detected=int(cap) if isinstance(cap, int) and cap > 0 else None,
        team_name=info.get("display_name"),
        health="ok",
        member_join_dates=canva_join_by_email,
        brand_creation_date=brand_created,
    )
    now_iso = _now()
    with write_txn(conn) as txn:
        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
        bump_inventory_revision(txn)

    # Auto-reconcile open invites that are now in member_emails
    open_invites = conn.execute(
        "SELECT * FROM invites WHERE status IN ('queued', 'inviting', 'invited', 'revoking', 'vanished')",
    ).fetchall()
    for o_inv in open_invites:
        o_email = o_inv["email"].strip().lower()
        if o_email in member_emails:
            j_ts = canva_join_by_email.get(o_email) or o_inv["joined_at"] or now_iso
            if o_inv["invited_at"] and str(j_ts) < str(o_inv["invited_at"]):
                j_ts = now_iso
            sub_days = o_inv["subscription_days"]
            mem_exp = compute_membership_expires_at(j_ts, sub_days)
            try:
                with write_txn(conn) as txn:
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'joined',
                               joined_at = ?,
                               membership_expires_at = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (j_ts, mem_exp, now_iso, o_inv["id"]),
                    )
                    if mem_exp:
                        txn.execute(
                            "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                            (mem_exp, now_iso, o_inv["order_code"]),
                        )
                    history.record_in_txn(
                        txn,
                        action=history.JOINED,
                        member_email=o_email,
                        team_id=team_id,
                        actor=o_inv["requested_by"] or history.WORKER_ACTOR,
                        reason="seen_in_roster_scan",
                        order_code=o_inv["order_code"],
                        at=now_iso,
                    )
                fulfill_hold(conn, o_inv["order_code"])
            except Exception:
                pass

    # Synchronize team_members persistent history (including historical join dates from Canva)
    with write_txn(conn) as txn:
        sync_team_members_in_txn(
            txn,
            team_id,
            members_raw,
            now_iso,
            brand_creation_date=brand_created,
            owner_email=owner_email,
        )

    # Auto-detect and populate account owner_email, owner_name, and label
    acc_id_val = team_row["account_id"] if "account_id" in team_row.keys() else None
    if acc_id_val:
        acc_row_full = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id_val,)).fetchone()
        if acc_row_full:
            cur_user_id = invite_lib._extract_canva_user_id(cookies)
            detected_owner_email = None
            detected_owner_name = None
            for m in members_raw:
                if cur_user_id and m.get("user_id") == cur_user_id and m.get("email"):
                    detected_owner_email = m.get("email")
                    detected_owner_name = m.get("display_name")
                    break
            if not detected_owner_email:
                for m in members_raw:
                    if m.get("role") in ("OWNER", "A") and m.get("email"):
                        detected_owner_email = m.get("email")
                        detected_owner_name = m.get("display_name")
                        break
            if not detected_owner_email:
                for m in members_raw:
                    if m.get("role") == "ADMIN" and m.get("email"):
                        detected_owner_email = m.get("email")
                        detected_owner_name = m.get("display_name")
                        break

            t_name = info.get("display_name")
            new_label = t_name or (f"team_{brand}" if brand else None)
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE accounts
                       SET owner_email = COALESCE(owner_email, ?),
                           owner_name = COALESCE(owner_name, ?),
                           label = CASE WHEN label LIKE 'team_%' OR label LIKE 'account_%' THEN COALESCE(?, label) ELSE label END,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (detected_owner_email, detected_owner_name or t_name, new_label, now_iso, acc_id_val),
                )

    # Read enriched team_members from DB so roster includes backfilled joined_at / order_code / is_initial
    try:
        db_members = conn.execute(
            """
            SELECT email, user_id, display_name, role, joined_at, first_seen_at,
                   is_initial, order_code, subscription_days, membership_expires_at,
                   last_active_at
              FROM team_members
             WHERE team_id = ?
             ORDER BY
                CASE WHEN role IN ('OWNER', 'A') THEN 1
                     WHEN role IN ('ADMIN') THEN 2
                     ELSE 3 END ASC,
                joined_at DESC,
                email ASC
            """,
            (team_id,),
        ).fetchall()
        enriched_members = [dict(r) for r in db_members] if db_members else members_raw
    except Exception:
        enriched_members = members_raw

    roster = {
        "members": enriched_members,
        "pending": pending_raw,
        "synced_at": now_iso,
    }
    _TEAM_ROSTER_CACHE[team_id] = roster
    return roster

