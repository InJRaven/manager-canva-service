"""Google Sheets <-> Service DB synchronization logic (plan v7 §7.7-§7.10, §13.4).

Enforces the v7 invariants:
  - `sheet_cookie_hash` is tracked separately from `cookie_hash` (which changes
    when the worker rotates cookies in the DB). Re-import from Sheet only
    triggers when the Sheet cell's hash differs from `sheet_cookie_hash`.
  - A blank cookie cell in Sheet never deletes or overwrites the DB session.
  - Sheet is the sole writer for `pool`, `sheet_enabled`, and `capacity_override`.
    `ops_paused` is a runtime-only Admin UI flag and is never overwritten by Sheet.
  - Transitioning `sheet_enabled` from `0 -> 1` captures `baseline_members_snapshot`
    if not already captured.
  - Any sellability change (`pool`, `sheet_enabled`, `capacity_override`) atomically
    bumps `inventory_revision` and emits `inventory.changed` for every affected pool.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from datetime import datetime, timezone

from app.db.connection import bump_inventory_revision, write_txn
from app.schemas.events import EventType
from app.security.session_crypto import encrypt_storage_state
from app.service import outbox
from sheets.cookie_parser import (
     DEFAULT_REQUIRED_COOKIES,
    compute_cookie_hash,
    parse_canva_cookies,
    to_storage_state_json,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_member_email(email: str, *, secret: str | None = None) -> str:
    """Return deterministic HMAC-SHA256 hex key for a normalized email."""
    norm = email.strip().lower()
    key = (secret or os.environ.get("CANVA_SECRET_KEY") or "canva-email-hash-key").encode("utf-8")
    return hmac.new(key, norm.encode("utf-8"), hashlib.sha256).hexdigest()


def import_account_session(
    conn: sqlite3.Connection,
    *,
    label: str,
    raw_cookie: str,
    owner_email: str | None = None,
    owner_name: str | None = None,
    sheet_row: int | None = None,
    from_sheet: bool = False,
    required_cookies: tuple[str, ...] = DEFAULT_REQUIRED_COOKIES,
    secret_key: str | None = None,
) -> dict:
    """Import or update an account session from raw cookie text (UI or Sheet).

    When `from_sheet=True`:
      - If `raw_cookie` is blank, returns `{"action": "skipped_blank"}` without
        touching the DB.
      - If `compute_cookie_hash(raw_cookie)` matches the account's existing
        `sheet_cookie_hash`, returns `{"action": "skipped_unchanged"}` even if
        `cookie_hash` in the DB was rotated since last import.
    """
    stripped = (raw_cookie or "").strip()
    if from_sheet and not stripped:
        return {"action": "skipped_blank", "account_id": None}

    raw_hash = compute_cookie_hash(stripped)
    existing = conn.execute(
        "SELECT * FROM accounts WHERE label = ?", (label,)
    ).fetchone()

    if from_sheet and existing is not None and existing["sheet_cookie_hash"] == raw_hash:
        return {"action": "skipped_unchanged", "account_id": existing["id"]}

    cookies = parse_canva_cookies(stripped, required_cookies=required_cookies)
    canonical_state = to_storage_state_json(cookies)
    state_hash = compute_cookie_hash(cookies)
    encrypted = encrypt_storage_state(canonical_state, secret_key=secret_key)
    now = _now()

    with write_txn(conn) as txn:
        if existing is None:
            sheet_hash_val = raw_hash if from_sheet else None
            cur = txn.execute(
                """
                INSERT INTO accounts
                    (label, owner_email, owner_name, storage_state, cookie_hash,
                     sheet_cookie_hash, session_status, health, sheet_row,
                     sheet_synced_at, enabled, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'active', 'ok', ?, ?, 1, ?)
                """,
                (
                    label,
                    owner_email,
                    owner_name,
                    encrypted,
                    state_hash,
                    sheet_hash_val,
                    sheet_row,
                    now if from_sheet else None,
                    now,
                ),
            )
            account_id = cur.lastrowid
            action = "inserted"
        else:
            account_id = existing["id"]
            sheet_hash_val = raw_hash if from_sheet else existing["sheet_cookie_hash"]
            txn.execute(
                """
                UPDATE accounts
                   SET owner_email = COALESCE(?, owner_email),
                       owner_name = COALESCE(?, owner_name),
                       storage_state = ?,
                       cookie_hash = ?,
                       sheet_cookie_hash = ?,
                       session_status = 'active',
                       health = 'ok',
                       sheet_row = COALESCE(?, sheet_row),
                       sheet_synced_at = CASE WHEN ? THEN ? ELSE sheet_synced_at END,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    owner_email,
                    owner_name,
                    encrypted,
                    state_hash,
                    sheet_hash_val,
                    sheet_row,
                    1 if from_sheet else 0,
                    now,
                    now,
                    account_id,
                ),
            )
            action = "updated"

    detected_brand = cookies.get("CB") or cookies.get("CBID")
    if not detected_brand and cookies.get("CAU"):
        try:
            import base64
            cau = cookies["CAU"]
            obj = json.loads(base64.urlsafe_b64decode(cau + "=" * (-len(cau) % 4)))
            if isinstance(obj, dict) and isinstance(obj.get("B"), str):
                detected_brand = obj["B"]
        except Exception:
            pass

    return {
        "action": action,
        "account_id": account_id,
        "cookie_hash": state_hash,
        "detected_brand_id": detected_brand,
    }


def rotate_account_cookies(
    conn: sqlite3.Connection,
    account_id: int,
    new_cookies: dict[str, str],
    *,
    secret_key: str | None = None,
) -> str:
    """Update `storage_state` and `cookie_hash` after runtime cookie rotation.

    Intentionally does NOT modify `sheet_cookie_hash` so the next Sheet poll
    will not overwrite the rotated session with the older Sheet cookie.
    """
    canonical_state = to_storage_state_json(new_cookies)
    new_hash = compute_cookie_hash(new_cookies)
    encrypted = encrypt_storage_state(canonical_state, secret_key=secret_key)
    now = _now()
    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE accounts
               SET storage_state = ?,
                   cookie_hash = ?,
                   last_keepalive_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (encrypted, new_hash, now, now, account_id),
        )
    return new_hash


def sync_team_metadata_from_sheet(
    conn: sqlite3.Connection,
    *,
    team_id: int,
    pool: str,
    sheet_enabled: bool | int,
    capacity_override: int | None,
) -> dict:
    """Apply Sheet metadata (`pool`, `sheet_enabled`, `capacity_override`) to a team.

    - Never touches `ops_paused` (Admin UI emergency runtime flag).
    - Captures `baseline_members_snapshot` when `sheet_enabled` transitions 0 -> 1
      and no baseline exists yet.
    - If `pool`, `sheet_enabled`, or `capacity_override` changed, bumps
      `inventory_revision` in the same transaction and emits `inventory.changed`
      for each affected pool.
    """
    team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if team is None:
        raise ValueError(f"team_id {team_id} not found")

    new_enabled = 1 if sheet_enabled else 0
    old_pool = team["pool"]
    old_enabled = team["sheet_enabled"]
    old_override = team["capacity_override"]

    changed = (
        old_pool != pool
        or old_enabled != new_enabled
        or old_override != capacity_override
    )

    now = _now()
    capture_baseline = (
        old_enabled == 0
        and new_enabled == 1
        and not team["baseline_members_snapshot"]
    )
    baseline_snap = (
        team["members_snapshot"] or json.dumps([])
        if capture_baseline
        else team["baseline_members_snapshot"]
    )
    baseline_at = now if capture_baseline else team["baseline_captured_at"]

    revision = None
    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE teams
               SET pool = ?,
                   sheet_enabled = ?,
                   capacity_override = ?,
                   baseline_members_snapshot = ?,
                   baseline_captured_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (
                pool,
                new_enabled,
                capacity_override,
                baseline_snap,
                baseline_at,
                now,
                team_id,
            ),
        )
        if changed:
            revision = bump_inventory_revision(txn)

    affected_pools: list[str] = []
    if changed and revision is not None:
        affected_pools = [old_pool] if old_pool == pool else [old_pool, pool]
        for p in affected_pools:
            outbox.emit(
                conn,
                EventType.INVENTORY_CHANGED,
                f"TEAM-{team_id}",
                pool=p,
                team_ref=str(team_id),
                detail={
                    "pool": p,
                    "inventory_revision": revision,
                    "reason": "sheet_metadata_sync",
                },
            )

    return {
        "changed": changed,
        "inventory_revision": revision,
        "affected_pools": affected_pools,
        "baseline_captured": capture_baseline,
    }


def sync_allowlist_for_team(
    conn: sqlite3.Connection,
    *,
    team_id: int,
    entries: list[dict],
    secret: str | None = None,
) -> int:
    """Sync Sheet Allowlist rows `[{"email": str, "note": str, "enabled": bool, "sheet_row": int}]`."""
    now = _now()
    count = 0
    with write_txn(conn) as txn:
        for item in entries:
            raw_email = (item.get("email") or "").strip().lower()
            if not raw_email:
                continue
            email_key = hash_member_email(raw_email, secret=secret)
            enabled = 1 if item.get("enabled", True) else 0
            note = item.get("note")
            sheet_row = item.get("sheet_row")
            txn.execute(
                """
                INSERT INTO member_allowlist
                    (team_id, email_key, note, enabled, sheet_row, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(team_id, email_key) DO UPDATE SET
                    note = excluded.note,
                    enabled = excluded.enabled,
                    sheet_row = excluded.sheet_row,
                    updated_at = excluded.updated_at
                """,
                (team_id, email_key, note, enabled, sheet_row, now),
            )
            count += 1
    return count

