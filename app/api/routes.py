"""Pure Headless Core REST API routes (:8080, /v1).

All routes here sit behind API-Key / HMAC auth (`require_hmac_auth`) and expose
the complete contract for satellite repositories (Admin WebUI, Telegram Bot,
Shop Backend):
  - Stock & Invites: `/v1/stock`, `/v1/invites`, `/v1/invites/{order_code}`,
    `/v1/invites/{order_code}/reinvite`, `/v1/invites/{order_code}/cancel`,
    `/v1/invites/{order_code}/resolve`
  - Teams & Roster: `/v1/teams`, `/v1/teams/scan-all`, `/v1/teams/{team_id}/scan`,
    `/v1/teams/{team_id}/roster`, `/v1/teams/{team_id}/ops-pause`,
    `/v1/teams/{team_id}/invite`, `/v1/teams/{team_id}/members/remove`,
    `/v1/teams/{team_id}/pending/delete`
  - Cookie Sessions: `/v1/sessions`, `/v1/sessions/import`,
    `/v1/sessions/import-form`, `/v1/sessions/{account_id}/pause-all-teams`
  - Real-time Event Stream: `/v1/events`
"""

from __future__ import annotations

import base64
import json
import os
import random
import sqlite3
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from pydantic import ValidationError

from app.api.auth import require_hmac_auth
from app.db.connection import bump_inventory_revision, connect, write_txn
from app.db.migrate import apply_schema
from app.schemas.api import (
    CancelRequest,
    DeletePendingRequest,
    DirectTeamInviteRequest,
    HistoryDeleteRequest,
    TeamPoolUpdateRequest,
    EventsQuery,
    InviteCreateRequest,
    InviteCreateResponse,
    InviteDetailResponse,
    ManualResolveRequest,
    MemberCustomerUpdateRequest,
    MemberJoinedAtUpdateRequest,
    MemberExpirationUpdateRequest,
    OpsPauseRequest,
    OrderExtendRequest,
    ReinviteRequest,
    RemoveMemberRequest,
    ReservationView,
    SessionImportRequest,
    StockResponse,
    TeamCreateRequest,
)
from app.schemas.events import EventsResponse, EventType, HoldState, InviteStatus
from app.service import history, invites, outbox, stock
from app.service.invites import (
    AdmissionError,
    AlreadyJoined,
    AlreadyMember,
    EmailActive,
    IdempotencyConflict,
    OrderClosed,
    PreconditionFailed,
    compute_membership_expires_at,
)
from app.service.stock import fulfill_hold, release_hold, team_free_seats
from app.service.teams import _now, _scan_and_cache_team, get_cached_roster, mask_email
from sheets.cookie_parser import CookieValidationError, parse_canva_cookies
from sheets.sync import import_account_session

router = APIRouter(dependencies=[Depends(require_hmac_auth)])

_default_temp_dir: tempfile.TemporaryDirectory[str] | None = None
_default_db_path: Path | None = None


def _resolve_db_path() -> Path:
    """Return the configured CANVA_DB_PATH, or a process-local temp DB file."""
    global _default_temp_dir, _default_db_path
    env_path = os.environ.get("CANVA_DB_PATH")
    if env_path:
        p = Path(env_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    if _default_db_path is None:
        _default_temp_dir = tempfile.TemporaryDirectory(prefix="canva_service_db_")
        _default_db_path = Path(_default_temp_dir.name) / "canva.db"
    return _default_db_path


def reset_default_db() -> None:
    """Reset the fallback temp DB (used by tests when CANVA_DB_PATH is unset)."""
    global _default_temp_dir, _default_db_path
    if _default_temp_dir is not None:
        try:
            _default_temp_dir.cleanup()
        except OSError:
            pass
    _default_temp_dir = None
    _default_db_path = None


async def get_db() -> Iterator[sqlite3.Connection]:
    """FastAPI dependency yielding a schema-migrated SQLite connection."""
    db_path = _resolve_db_path()
    conn = connect(db_path)
    try:
        apply_schema(conn)
        yield conn
    finally:
        conn.close()


# =============================================================================
# B. Stock & Invites (/v1/stock, /v1/invites)
# =============================================================================


@router.get("/stock", response_model=StockResponse, tags=["Stock & Invites"])
async def get_stock(
    pool: str = Query(default="canva_default"),
    conn: sqlite3.Connection = Depends(get_db),
) -> StockResponse:
    available, revision = stock.pool_available(conn, pool)
    return StockResponse(
        available=available,
        as_of=datetime.now(UTC),
        inventory_revision=max(1, revision),
    )


@router.get("/invites", tags=["Stock & Invites"])
async def list_invites(
    reveal: bool = Query(default=False, description="Reveal full customer email."),
    reveal_email: bool = Query(default=False, description="Alias for reveal."),
    status: str | None = Query(default=None, description="Filter by invite status."),
    pool: str | None = Query(default=None, description="Filter by pool."),
    q: str | None = Query(default=None, description="Search by order_code or email substring."),
    limit: int = Query(default=200, ge=1, le=1000),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    show_email = reveal or reveal_email
    sql = """
        SELECT i.*, r.hold_state, r.hold_reason, r.release_reason
          FROM invites i
          LEFT JOIN order_reservations r ON r.order_code = i.order_code
         WHERE 1 = 1
    """
    params: list[object] = []
    if status:
        sql += " AND i.status = ?"
        params.append(status.strip())
    if pool:
        sql += " AND i.pool = ?"
        params.append(pool.strip())
    if q:
        q_like = f"%{q.strip().lower()}%"
        sql += " AND (LOWER(i.order_code) LIKE ? OR LOWER(i.email) LIKE ?)"
        params.extend([q_like, q_like])
    sql += " ORDER BY i.id DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(sql, params).fetchall()
    items = []
    for r in rows:
        entry = {
            "id": r["id"],
            "order_code": r["order_code"],
            "attempt": r["attempt"],
            "invite_round": r["invite_round"],
            "email_masked": mask_email(r["email"]),
            "pool": r["pool"],
            "team_id": r["team_id"],
            "status": r["status"],
            "worker_attempts": r["worker_attempts"],
            "last_error": r["last_error"],
            "failure_reason": r["failure_reason"],
            "hold_state": r["hold_state"],
            "hold_reason": r["hold_reason"],
            "release_reason": r["release_reason"],
            "subscription_days": r["subscription_days"],
            "joined_at": r["joined_at"],
            "membership_expires_at": r["membership_expires_at"],
            "created_at": r["created_at"],
        }
        if show_email:
            entry["email"] = r["email"]
        items.append(entry)
    return {"invites": items}


def _stamp_requested_by(
    conn: sqlite3.Connection, order_code: str, actor: str | None, role: str | None = None
) -> None:
    """Remember which admin created the order (for the worker's later invite.sent /
    invite.joined history rows) and the Canva role the worker must invite with.
    Runs before any worker tick, since the worker sends the actual invite."""
    if not actor and not role:
        return
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE invites SET requested_by = COALESCE(requested_by, ?), role = COALESCE(role, ?) "
            "WHERE order_code = ?",
            (actor, role, order_code),
        )


@router.post("/invites", response_model=InviteCreateResponse, tags=["Stock & Invites"])
async def create_invite(
    req: InviteCreateRequest,
    conn: sqlite3.Connection = Depends(get_db),
    x_actor: str | None = Header(default=None, alias="X-Actor"),
) -> InviteCreateResponse:
    email_norm = str(req.email).strip().lower()
    sub_days_req = (
        req.subscription_days
        if req.subscription_days is not None
        else req.duration_days
    )
    try:
        result = invites.admit(
            conn,
            order_code=req.order_code,
            email=email_norm,
            attempt=req.attempt,
            pool=req.pool,
            user_ref=req.user_ref,
            subscription_days=sub_days_req,
        )
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail="idempotency_conflict") from exc
    except OrderClosed as exc:
        raise HTTPException(status_code=409, detail="order_closed") from exc
    except EmailActive as exc:
        raise HTTPException(status_code=409, detail="email_active") from exc
    except AlreadyMember as exc:
        raise HTTPException(status_code=409, detail="already_member") from exc
    except AdmissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _stamp_requested_by(conn, req.order_code, history.actor_from_header(x_actor), req.role)

    if req.run_immediately:
        from worker.runner import run_worker_tick

        run_worker_tick(conn)
        detail = invites.get_detail(conn, req.order_code)
        if detail and detail.get("status"):
            result["status"] = detail["status"]

    return InviteCreateResponse(
        status=InviteStatus(result["status"]),
        service_accepted_at=result["service_accepted_at"],
        accepted_revision=result["accepted_revision"],
        wait_reason=result["wait_reason"],
        subscription_days=result.get("subscription_days"),
    )


@router.get("/invites/{order_code}", response_model=InviteDetailResponse, tags=["Stock & Invites"])
async def get_invite(
    order_code: str,
    conn: sqlite3.Connection = Depends(get_db),
) -> InviteDetailResponse:
    detail = invites.get_detail(conn, order_code)
    if detail is None or detail["reservation"] is None:
        raise HTTPException(status_code=404, detail="not_found")

    res = detail["reservation"]
    team_ref = str(res["team_ref"]) if res["team_ref"] is not None else None
    return InviteDetailResponse(
        order_code=order_code,
        status=InviteStatus(detail["status"] or "cancelled"),
        attempt=detail["attempt"],
        invite_round=detail["invite_round"],
        email=detail["email"],
        pool=detail["pool"] or "canva_default",
        subscription_days=detail.get("subscription_days"),
        joined_at=detail.get("joined_at"),
        membership_expires_at=detail.get("membership_expires_at"),
        reservation=ReservationView(
            hold_state=HoldState(res["hold_state"]),
            hold_reason=res["hold_reason"],
            hold_deadline_at=res["hold_deadline_at"],
            accepted_revision=res["accepted_revision"],
            team_ref=team_ref,
            release_reason=res["release_reason"],
            subscription_days=res.get("subscription_days"),
            membership_expires_at=res.get("membership_expires_at"),
        ),
        history=detail["history"],
    )


@router.post(
    "/invites/{order_code}/reinvite", response_model=InviteCreateResponse, tags=["Stock & Invites"]
)
async def reinvite(
    order_code: str,
    req: ReinviteRequest,
    conn: sqlite3.Connection = Depends(get_db),
    x_actor: str | None = Header(default=None, alias="X-Actor"),
) -> InviteCreateResponse:
    existing = invites.get_detail(conn, order_code)
    if existing is None:
        raise HTTPException(status_code=404, detail="not_found")

    email_norm = str(req.email).strip().lower()
    sub_days_req = (
        req.subscription_days
        if req.subscription_days is not None
        else req.duration_days
    )
    try:
        result = invites.reinvite(
            conn,
            order_code=order_code,
            email=email_norm,
            attempt=req.attempt,
            subscription_days=sub_days_req,
        )
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail="idempotency_conflict") from exc
    except OrderClosed as exc:
        raise HTTPException(status_code=409, detail="order_closed") from exc
    except EmailActive as exc:
        raise HTTPException(status_code=409, detail="email_active") from exc
    except AlreadyMember as exc:
        raise HTTPException(status_code=409, detail="already_member") from exc
    except PreconditionFailed as exc:
        raise HTTPException(status_code=409, detail="precondition_failed") from exc
    except AdmissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # A reinvite keeps the role of the earlier attempt.
    prior_role = conn.execute(
        "SELECT role FROM invites WHERE order_code = ? AND role IS NOT NULL ORDER BY attempt DESC LIMIT 1",
        (order_code,),
    ).fetchone()
    _stamp_requested_by(
        conn, order_code, history.actor_from_header(x_actor), prior_role["role"] if prior_role else None
    )

    return InviteCreateResponse(
        status=InviteStatus(result["status"]),
        service_accepted_at=result["service_accepted_at"],
        accepted_revision=result["accepted_revision"],
        wait_reason=result["wait_reason"],
        subscription_days=result.get("subscription_days"),
    )


@router.post(
    "/invites/{order_code}/cancel", response_model=InviteCreateResponse, tags=["Stock & Invites"]
)
async def cancel_invite(
    order_code: str,
    req: CancelRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> InviteCreateResponse:
    try:
        invites.cancel(conn, order_code=order_code, pool=req.pool)
    except AlreadyJoined as exc:
        raise HTTPException(status_code=409, detail="already_joined") from exc
    except PreconditionFailed as exc:
        raise HTTPException(status_code=409, detail="precondition_failed") from exc
    except AdmissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    detail = invites.get_detail(conn, order_code)
    res = detail["reservation"] if detail else None
    accepted_rev = res["accepted_revision"] if res else None
    return InviteCreateResponse(
        status=InviteStatus.CANCELLED,
        service_accepted_at=datetime.now(UTC),
        accepted_revision=accepted_rev,
        wait_reason=None,
    )


@router.post("/invites/{order_code}/resolve", tags=["Stock & Invites"])
async def manual_resolve_invite(
    order_code: str,
    req: ManualResolveRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    inv = conn.execute(
        "SELECT * FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
        (order_code,),
    ).fetchone()
    if inv is None:
        raise HTTPException(status_code=404, detail="order_not_found")

    now = _now()
    if req.resolution == "joined":
        sub_days = inv["subscription_days"]
        mem_exp = compute_membership_expires_at(now, sub_days)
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
                (now, mem_exp, now, inv["id"]),
            )
            if mem_exp:
                txn.execute(
                    "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                    (mem_exp, now, order_code),
                )
            txn.execute(
                "INSERT INTO audit (invite_id, team_id, kind, detail) VALUES (?, ?, 'manual_resolve', ?)",
                (
                    inv["id"],
                    inv["team_id"],
                    json.dumps(
                        {
                            "resolution": "joined",
                            "note": req.note,
                            "subscription_days": sub_days,
                            "membership_expires_at": mem_exp,
                        }
                    ),
                ),
            )
        fulfill_hold(conn, order_code)
        outbox.emit(
            conn,
            EventType.INVITE_JOINED,
            order_code,
            pool=inv["pool"],
            attempt=inv["attempt"],
            invite_round=inv["invite_round"],
            email=inv["email"],
            team_ref=str(inv["team_id"]) if inv["team_id"] else None,
            detail={
                "manual_resolve": True,
                "subscription_days": sub_days,
                "membership_expires_at": mem_exp,
            },
        )
        return {
            "order_code": order_code,
            "status": "joined",
            "subscription_days": sub_days,
            "joined_at": now,
            "membership_expires_at": mem_exp,
        }

    if req.resolution == "not_joined_expired":
        with write_txn(conn) as txn:
            txn.execute(
                """
                UPDATE invites
                   SET status = 'expired',
                       updated_at = ?
                 WHERE id = ?
                """,
                (now, inv["id"]),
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
                (now, order_code),
            )
            bump_inventory_revision(txn)
            txn.execute(
                "INSERT INTO audit (invite_id, team_id, kind, detail) VALUES (?, ?, 'manual_resolve', ?)",
                (
                    inv["id"],
                    inv["team_id"],
                    json.dumps({"resolution": "not_joined_expired", "note": req.note}),
                ),
            )
        outbox.emit(
            conn,
            EventType.INVITE_EXPIRED,
            order_code,
            pool=inv["pool"],
            attempt=inv["attempt"],
            invite_round=inv["invite_round"],
            email=inv["email"],
            team_ref=str(inv["team_id"]) if inv["team_id"] else None,
            detail={"manual_resolve": True},
        )
        return {"order_code": order_code, "status": "expired"}

    raise HTTPException(status_code=400, detail="invalid_resolution")


@router.post("/invites/{order_code}/extend", tags=["Stock & Invites"])
async def extend_order_subscription(
    order_code: str,
    req: OrderExtendRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Update, extend, or clear (`unlimited=true`) the timed membership for an `order_code`.

    - If the user has not joined yet (`queued` / `invited`), updating `subscription_days` or
      `extend_days` updates the pending duration so the countdown starts with the new duration
      once they join.
    - If the user has already joined (`joined`), recalculates or extends `membership_expires_at`
      across `invites`, `order_reservations`, and `team_members`.
    """
    inv = conn.execute(
        "SELECT * FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
        (order_code,),
    ).fetchone()
    if inv is None:
        raise HTTPException(status_code=404, detail="order_not_found")

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    sub_days_input = (
        req.subscription_days
        if req.subscription_days is not None
        else req.duration_days
    )

    new_sub_days = inv["subscription_days"]
    new_mem_exp = inv["membership_expires_at"]
    joined_at = inv["joined_at"]

    if req.unlimited or (sub_days_input is not None and sub_days_input == 0):
        new_sub_days = None
        new_mem_exp = None
    elif req.expires_at:
        new_mem_exp = (
            req.expires_at.isoformat()
            if isinstance(req.expires_at, datetime)
            else str(req.expires_at).strip()
        )
    elif req.extend_days is not None:
        new_sub_days = (int(new_sub_days or 0) + int(req.extend_days))
        if inv["status"] == "joined":
            base_iso = new_mem_exp or joined_at or now_iso
            try:
                base_dt = datetime.fromisoformat(base_iso.replace("Z", "+00:00"))
                if base_dt.tzinfo is None:
                    base_dt = base_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                base_dt = now_dt
            if base_dt < now_dt:
                base_dt = now_dt
            new_mem_exp = (base_dt + timedelta(days=int(req.extend_days))).isoformat()
        else:
            new_mem_exp = None
    elif sub_days_input is not None and sub_days_input > 0:
        new_sub_days = int(sub_days_input)
        if inv["status"] == "joined":
            base_iso = (joined_at or now_iso) if req.from_joined_at else now_iso
            new_mem_exp = compute_membership_expires_at(base_iso, new_sub_days)
        else:
            new_mem_exp = None
    else:
        raise HTTPException(
            status_code=400,
            detail="provide subscription_days, extend_days, expires_at, or unlimited=true",
        )

    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE invites
               SET subscription_days = ?,
                   membership_expires_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (new_sub_days, new_mem_exp, now_iso, inv["id"]),
        )
        txn.execute(
            """
            UPDATE order_reservations
               SET subscription_days = ?,
                   membership_expires_at = ?,
                   updated_at = ?
             WHERE order_code = ?
            """,
            (new_sub_days, new_mem_exp, now_iso, order_code),
        )
        if inv["team_id"] is not None:
            txn.execute(
                """
                UPDATE team_members
                   SET subscription_days = ?,
                       membership_expires_at = ?,
                       updated_at = ?
                 WHERE team_id = ? AND LOWER(TRIM(email)) = LOWER(TRIM(?))
                """,
                (new_sub_days, new_mem_exp, now_iso, inv["team_id"], inv["email"]),
            )
        else:
            txn.execute(
                """
                UPDATE team_members
                   SET subscription_days = ?,
                       membership_expires_at = ?,
                       updated_at = ?
                 WHERE order_code = ? OR LOWER(TRIM(email)) = LOWER(TRIM(?))
                """,
                (new_sub_days, new_mem_exp, now_iso, order_code, inv["email"]),
            )
        txn.execute(
            "INSERT INTO audit (invite_id, team_id, kind, detail) VALUES (?, ?, 'subscription_extended', ?)",
            (
                inv["id"],
                inv["team_id"],
                json.dumps(
                    {
                        "order_code": order_code,
                        "email": inv["email"],
                        "subscription_days": new_sub_days,
                        "membership_expires_at": new_mem_exp,
                    }
                ),
            ),
        )

    return {
        "status": "ok",
        "order_code": order_code,
        "invite_status": inv["status"],
        "email": inv["email"],
        "team_id": inv["team_id"],
        "subscription_days": new_sub_days,
        "joined_at": joined_at,
        "membership_expires_at": new_mem_exp,
    }


# =============================================================================
# C. Teams & Members (/v1/teams)
# =============================================================================


@router.get("/teams", tags=["Teams & Members"])
async def get_teams(
    pool: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
    include_roster: bool = Query(default=False),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    query = "SELECT * FROM teams WHERE 1 = 1"
    params: list[object] = []
    # Owner of each team's Canva account, so one account's teams can be grouped.
    owners = {
        int(a["id"]): a
        for a in conn.execute("SELECT id, label, owner_email, owner_name FROM accounts").fetchall()
    }
    if not include_inactive:
        query += " AND sheet_enabled = 1 AND ops_paused = 0 AND health = 'ok'"
    if pool:
        query += " AND pool = ?"
        params.append(pool)
    query += " ORDER BY id ASC"

    rows = conn.execute(query, params).fetchall()
    teams_out = []
    for r in rows:
        tid = int(r["id"])
        roster = None
        if include_roster:
            roster = get_cached_roster(tid)
            if roster is None and r["external_team_id"]:
                try:
                    roster = _scan_and_cache_team(conn, r)
                    r = conn.execute("SELECT * FROM teams WHERE id = ?", (tid,)).fetchone()
                except Exception:
                    roster = {"members": [], "pending": [], "synced_at": None}

        acc = owners.get(int(r["account_id"])) if r["account_id"] is not None else None
        item = {
            "id": r["id"],
            "account_id": r["account_id"],
            "account_label": acc["label"] if acc else None,
            "owner_email": acc["owner_email"] if acc else None,
            "owner_name": acc["owner_name"] if acc else None,
            "external_team_id": r["external_team_id"],
            "team_name": r["team_name"],
            "plan_name": r["plan_name"],
            "pool": r["pool"],
            "capacity": r["capacity_override"] or r["capacity_detected"],
            "capacity_detected": r["capacity_detected"],
            "capacity_override": r["capacity_override"],
            "members_count": r["members_count"] or 0,
            "pending_count": r["pending_count"] or 0,
            "free_seats": team_free_seats(conn, r),
            "sheet_enabled": bool(r["sheet_enabled"]),
            "ops_paused": bool(r["ops_paused"]),
            "health": r["health"],
            "profile_synced_at": r["profile_synced_at"],
        }
        if include_roster:
            item["roster"] = roster
        teams_out.append(item)
    return {"teams": teams_out}


@router.post("/teams", tags=["Teams & Members"])
async def create_or_update_team(
    req: TeamCreateRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    acc = conn.execute("SELECT id FROM accounts WHERE id = ?", (req.account_id,)).fetchone()
    if acc is None:
        raise HTTPException(status_code=404, detail="account_not_found")

    now = _now()
    enabled_int = 1 if req.sheet_enabled else 0
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 sheet_enabled, ops_paused, health, profile_synced_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, 'ok', ?, ?)
            ON CONFLICT(external_team_id) WHERE external_team_id IS NOT NULL DO UPDATE SET
                account_id = excluded.account_id,
                team_name = excluded.team_name,
                pool = excluded.pool,
                capacity_detected = excluded.capacity_detected,
                sheet_enabled = excluded.sheet_enabled,
                health = 'ok',
                profile_synced_at = excluded.profile_synced_at,
                updated_at = excluded.updated_at
            RETURNING id
            """,
            (
                req.account_id,
                req.external_team_id,
                req.team_name,
                req.pool,
                req.capacity_detected,
                enabled_int,
                now,
                now,
            ),
        )
        team_id = cur.fetchone()[0]
        rev = bump_inventory_revision(txn)

    return {"status": "ok", "team_id": team_id, "inventory_revision": rev}


@router.post("/teams/scan-all", tags=["Teams & Members"])
async def scan_all_teams(conn: sqlite3.Connection = Depends(get_db)) -> dict:
    """Scan all teams directly on Canva to sync real `capacity_detected`, `members`, and `pending`."""
    rows = conn.execute("SELECT * FROM teams ORDER BY id ASC").fetchall()
    scanned = []
    for t in rows:
        if not t["external_team_id"]:
            continue
        roster = _scan_and_cache_team(conn, t)
        t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (t["id"],)).fetchone()
        scanned.append(
            {
                "team_id": t["id"],
                "external_team_id": t["external_team_id"],
                "team_name": t_after["team_name"],
                "capacity_detected": t_after["capacity_detected"],
                "members_count": len(roster["members"]),
                "pending_count": len(roster["pending"]),
                "free_seats": team_free_seats(conn, t_after),
            }
        )
    return {"status": "ok", "scanned": scanned}


@router.post("/teams/{team_id}/scan", tags=["Teams & Members"])
async def scan_single_team(
    team_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if not t or not t["external_team_id"]:
        raise HTTPException(status_code=404, detail="team_not_found")
    roster = _scan_and_cache_team(conn, t)
    t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    return {
        "status": "ok",
        "team_id": team_id,
        "external_team_id": t_after["external_team_id"],
        "team_name": t_after["team_name"],
        "capacity_detected": t_after["capacity_detected"],
        "members_count": len(roster["members"]),
        "pending_count": len(roster["pending"]),
        "free_seats": team_free_seats(conn, t_after),
        "roster": roster,
    }


@router.get("/history", tags=["Teams & Members"])
async def list_membership_history(
    team_id: int | None = Query(default=None),
    email: str | None = Query(default=None, description="Lọc email thành viên (chứa chuỗi)."),
    action: str | None = Query(default=None, description="invited | joined | kicked | expired_kicked | left"),
    pool: list[str] | None = Query(default=None, description="Lặp lại để lọc nhiều pool."),
    since: str | None = Query(default=None, description="ISO-8601, bao gồm."),
    until: str | None = Query(default=None, description="ISO-8601, không bao gồm."),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Lịch sử mời / vào team / kick / tự rời, mới nhất trước. Mỗi dòng giữ tên team,
    mã Canva team, pool và email chủ team tại thời điểm xảy ra."""
    where: list[str] = []
    params: list = []
    if team_id is not None:
        where.append("team_id = ?")
        params.append(team_id)
    if email and email.strip():
        where.append("member_email LIKE ?")
        params.append(f"%{email.strip().lower()}%")
    if action:
        if action not in history.ACTIONS:
            raise HTTPException(status_code=400, detail="invalid_action")
        where.append("action = ?")
        params.append(action)
    if pool:
        where.append(f"pool IN ({','.join('?' * len(pool))})")
        params.extend(pool)
    for value, op in ((since, ">="), (until, "<")):
        if not value:
            continue
        # Stored values are UTC isoformat(); normalize "...Z" / local offsets to match.
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid_datetime") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        where.append(f"at {op} ?")
        params.append(dt.astimezone(timezone.utc).isoformat())
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    total = conn.execute(f"SELECT COUNT(*) FROM membership_history {clause}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM membership_history {clause} ORDER BY at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


@router.post("/history/delete", tags=["Teams & Members"])
async def delete_membership_history(
    req: HistoryDeleteRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Xoá lịch sử thành viên: theo danh sách `ids`, hoặc toàn bộ khi `all=true`."""
    if req.all:
        sql, params = "DELETE FROM membership_history", ()
    elif req.ids:
        sql = f"DELETE FROM membership_history WHERE id IN ({','.join('?' * len(req.ids))})"
        params = tuple(req.ids)
    else:
        raise HTTPException(status_code=400, detail="missing_ids_or_all")
    with write_txn(conn) as txn:
        deleted = txn.execute(sql, params).rowcount
    return {"status": "ok", "deleted": deleted}


@router.get("/teams/{team_id}/roster", tags=["Teams & Members"])
@router.get("/teams/{team_id}/members", tags=["Teams & Members"], include_in_schema=False)
async def get_team_roster(
    team_id: int,
    scan: bool = Query(default=False),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Return full member roster (`email`, `user_id`, `display_name`, `customer_name`, `role`, `joined_at`, `order_code`) and `pending` invitations."""
    result = _get_team_roster(conn, team_id, scan)
    # Roster usually comes from the scan cache, which goes stale as soon as an
    # admin edits a member (expiry, customer name). Overlay the locally-owned
    # fields from team_members so edits show up without a re-scan.
    local_fields = (
        "customer_name",
        "subscription_days",
        "membership_expires_at",
        "joined_at",
        "joined_at_manual",
    )
    local = {
        r["email"].strip().lower(): {f: r[f] for f in local_fields}
        for r in conn.execute(
            f"SELECT email, {', '.join(local_fields)} FROM team_members WHERE team_id = ?",
            (team_id,),
        ).fetchall()
    }
    result["members"] = [
        {**m, **local.get(str(m.get("email") or "").strip().lower(), {"customer_name": None})}
        for m in result["members"]
    ]
    return result


def _get_team_roster(conn: sqlite3.Connection, team_id: int, scan: bool) -> dict:
    t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if t is None:
        raise HTTPException(status_code=404, detail="team_not_found")

    if scan and t["external_team_id"]:
        try:
            roster = _scan_and_cache_team(conn, t)
            t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            return {
                "ok": True,
                "team_id": team_id,
                "team_name": t_after["team_name"],
                "free_seats": team_free_seats(conn, t_after),
                "members": roster.get("members", []),
                "pending": roster.get("pending", []),
                "synced_at": roster.get("synced_at"),
            }
        except Exception:
            pass

    roster = get_cached_roster(team_id)
    if roster and roster.get("members"):
        return {
            "ok": True,
            "team_id": team_id,
            "team_name": t["team_name"],
            "free_seats": team_free_seats(conn, t),
            "members": roster.get("members", []),
            "pending": roster.get("pending", []),
            "synced_at": roster.get("synced_at"),
        }

    try:
        member_rows = conn.execute(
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
    except Exception:
        member_rows = []

    if member_rows:
        members_list = [dict(r) for r in member_rows]
        return {
            "ok": True,
            "team_id": team_id,
            "team_name": t["team_name"],
            "free_seats": team_free_seats(conn, t),
            "members": members_list,
            "pending": [],
            "synced_at": t["profile_synced_at"],
        }

    if t["external_team_id"]:
        try:
            roster = _scan_and_cache_team(conn, t)
            t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            return {
                "ok": True,
                "team_id": team_id,
                "team_name": t_after["team_name"],
                "free_seats": team_free_seats(conn, t_after),
                "members": roster.get("members", []),
                "pending": roster.get("pending", []),
                "synced_at": roster.get("synced_at"),
            }
        except Exception:
            pass

    return {
        "ok": True,
        "team_id": team_id,
        "team_name": t["team_name"],
        "free_seats": team_free_seats(conn, t),
        "members": [],
        "pending": [],
        "synced_at": None,
    }


@router.post("/teams/{team_id}/pool", tags=["Teams & Members"])
async def update_team_pool(
    team_id: int,
    req: TeamPoolUpdateRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Chuyển team sang pool khác (= shop khác). Đơn, đặt chỗ và lịch sử đã gắn với
    team đi theo team. Từ chối khi team còn lời mời đang xử lý."""
    team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if team is None:
        raise HTTPException(status_code=404, detail="team_not_found")
    new_pool = req.pool.strip()
    old_pool = team["pool"]
    if new_pool == old_pool:
        return {"team_id": team_id, "pool": new_pool, "moved": False}

    busy = conn.execute(
        "SELECT COUNT(*) FROM invites WHERE team_id = ? "
        "AND status IN ('queued', 'inviting', 'invited', 'revoking', 'vanished')",
        (team_id,),
    ).fetchone()[0]
    if busy:
        raise HTTPException(status_code=409, detail="team_has_open_invites")

    now = _now()
    with write_txn(conn) as txn:
        txn.execute("UPDATE teams SET pool = ?, updated_at = ? WHERE id = ?", (new_pool, now, team_id))
        txn.execute("UPDATE invites SET pool = ? WHERE team_id = ?", (new_pool, team_id))
        txn.execute("UPDATE order_reservations SET pool = ? WHERE team_id = ?", (new_pool, team_id))
        txn.execute("UPDATE membership_history SET pool = ? WHERE team_id = ?", (new_pool, team_id))
        revision = bump_inventory_revision(txn)
        txn.execute(
            "INSERT INTO audit (account_id, team_id, kind, detail) VALUES (?, ?, 'team_pool_changed', ?)",
            (team["account_id"], team_id, json.dumps({"from": old_pool, "to": new_pool})),
        )

    for pool in (old_pool, new_pool):
        outbox.emit(
            conn,
            EventType.INVENTORY_CHANGED,
            f"TEAM-{team_id}",
            pool=pool,
            team_ref=str(team_id),
            detail={"pool": pool, "inventory_revision": revision, "reason": "team_pool_changed"},
        )
    return {"team_id": team_id, "pool": new_pool, "previous_pool": old_pool, "moved": True}


@router.post("/teams/{team_id}/ops-pause", tags=["Teams & Members"])
async def toggle_team_ops_pause(
    team_id: int,
    req: OpsPauseRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if team is None:
        raise HTTPException(status_code=404, detail="team_not_found")

    new_val = 1 if req.ops_paused else 0
    now = _now()
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE teams SET ops_paused = ?, updated_at = ? WHERE id = ?",
            (new_val, now, team_id),
        )
        revision = bump_inventory_revision(txn)
        txn.execute(
            "INSERT INTO audit (account_id, team_id, kind, detail) VALUES (?, ?, 'ops_paused_toggle', ?)",
            (
                team["account_id"],
                team_id,
                json.dumps({"ops_paused": req.ops_paused, "reason": req.reason}),
            ),
        )

    outbox.emit(
        conn,
        EventType.INVENTORY_CHANGED,
        f"TEAM-{team_id}",
        pool=team["pool"],
        team_ref=str(team_id),
        detail={
            "pool": team["pool"],
            "inventory_revision": revision,
            "reason": "ops_paused" if req.ops_paused else "ops_unpaused",
        },
    )
    return {
        "team_id": team_id,
        "ops_paused": req.ops_paused,
        "inventory_revision": revision,
    }


@router.post("/teams/{team_id}/invite", tags=["Teams & Members"])
async def invite_member_to_team(
    team_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Directly invite an email into a specific Canva team (`team_id`). Supports both JSON and Form bodies."""
    ctype = (request.headers.get("content-type") or "").lower()
    sub_days_req: int | None = None
    if "application/json" in ctype:
        body = await request.json()
        parsed = DirectTeamInviteRequest(**body)
        email = str(parsed.email)
        order_code = parsed.order_code or ""
        invite_role = parsed.role
        sub_days_req = (
            parsed.subscription_days
            if parsed.subscription_days is not None
            else parsed.duration_days
        )
    else:
        form = await request.form()
        email = str(form.get("email") or "").strip()
        order_code = str(form.get("order_code") or "").strip()
        invite_role = str(form.get("role") or "B").strip().upper()
        if invite_role not in ("B", "C"):
            raise HTTPException(status_code=400, detail="invalid_role")
        raw_days = form.get("subscription_days") or form.get("duration_days")
        if raw_days is not None and str(raw_days).strip():
            try:
                sub_days_req = int(str(raw_days).strip())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="invalid_subscription_days") from exc
        if not email:
            raise HTTPException(status_code=400, detail="missing_email")

    t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if t is None:
        raise HTTPException(status_code=404, detail="team_not_found")
    if t["ops_paused"]:
        raise HTTPException(status_code=400, detail="team_ops_paused")

    from worker.runner import run_worker_tick

    email_clean = email.strip().lower()
    # The order code carries the shop's (Vietnam) date; the container clock is UTC.
    now_dt = datetime.now(timezone(timedelta(hours=7)))
    if not order_code.strip():
        order_code = f"DH_{now_dt.strftime('%Y%m%d')}_{random.randint(1000, 9999)}"
    else:
        order_code = order_code.strip()

    pool = t["pool"] or "canva_default"

    existing_joined = conn.execute(
        "SELECT 1 FROM invites WHERE pool = ? AND LOWER(TRIM(email)) = LOWER(TRIM(?)) AND status = 'joined' LIMIT 1",
        (pool, email_clean),
    ).fetchone()
    if existing_joined is not None:
        try:
            _scan_and_cache_team(conn, t)
        except Exception:
            pass

    try:
        admit_res = invites.admit(
            conn,
            order_code=order_code,
            email=email_clean,
            attempt=1,
            pool=pool,
            subscription_days=sub_days_req,
        )
    except AdmissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE order_reservations SET team_id = ? WHERE order_code = ?",
            (team_id, order_code),
        )
        txn.execute(
            "UPDATE invites SET team_id = ?, requested_by = COALESCE(requested_by, ?), role = ? "
            "WHERE order_code = ? AND attempt = 1",
            (team_id, history.actor_from_header(request.headers.get("X-Actor")), invite_role, order_code),
        )

    worker_summary = run_worker_tick(conn)
    roster = {"members": [], "pending": []}
    try:
        roster = _scan_and_cache_team(conn, t)
    except Exception:
        pass

    inv_row = conn.execute(
        "SELECT status, last_error, subscription_days, joined_at, membership_expires_at "
        "FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
        (order_code,),
    ).fetchone()

    return {
        "status": "ok",
        "accepted": bool(inv_row and inv_row["status"] in ("invited", "joined")),
        "invite_status": inv_row["status"] if inv_row else None,
        "last_error": inv_row["last_error"] if inv_row else None,
        "team_id": team_id,
        "team_name": t["team_name"],
        "order_code": order_code,
        "email": email_clean,
        "subscription_days": inv_row["subscription_days"] if inv_row else admit_res.get("subscription_days"),
        "joined_at": inv_row["joined_at"] if inv_row else None,
        "membership_expires_at": inv_row["membership_expires_at"] if inv_row else None,
        "worker_tick": worker_summary["processed"],
        "members_count": len(roster["members"]),
        "pending_count": len(roster["pending"]),
        "pending": roster["pending"],
    }


@router.post("/teams/{team_id}/pending/delete", tags=["Teams & Members"])
async def delete_team_pending_invite(
    team_id: int,
    req: DeletePendingRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Revoke a pending invitation directly on Canva and release any active hold for that email."""
    from worker.canva_client import TeamSnapshot  # noqa: F401 - ensures tools/ on sys.path
    from worker.reconcile import _load_account_cookies
    import invite_lib

    t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if t is None or not t["external_team_id"]:
        raise HTTPException(status_code=404, detail="team_not_found")
    norm_email = req.email.strip().lower()
    cookies = _load_account_cookies(conn, int(t["account_id"]))
    status_code = invite_lib.delete(t["external_team_id"], req.email.strip(), cookies)

    now_iso = _now()
    affected_orders: list[str] = []
    with write_txn(conn) as txn:
        inv_rows = txn.execute(
            """
            SELECT id, order_code FROM invites
             WHERE team_id = ?
               AND LOWER(TRIM(email)) = ?
               AND status IN ('queued', 'inviting', 'invited', 'vanished', 'revoking')
            """,
            (team_id, norm_email),
        ).fetchall()
        for ir in inv_rows:
            affected_orders.append(ir["order_code"])
            txn.execute(
                """
                UPDATE invites
                   SET status = 'cancelled',
                       closed_at = ?,
                       last_error = 'pending_deleted',
                       updated_at = ?
                 WHERE id = ?
                """,
                (now_iso, now_iso, ir["id"]),
            )
        if affected_orders:
            bump_inventory_revision(txn)

    for oc in affected_orders:
        release_hold(conn, oc, "pending_deleted")

    roster = {"members": [], "pending": []}
    try:
        roster = _scan_and_cache_team(conn, t)
    except Exception:
        pass
    return {
        "status": "ok",
        "canva_status": status_code,
        "deleted_email": req.email.strip(),
        "affected_orders": affected_orders,
        "members_count": len(roster["members"]),
        "pending_count": len(roster["pending"]),
        "pending": roster["pending"],
    }


@router.post("/teams/{team_id}/members/remove", tags=["Teams & Members"])
@router.post("/teams/{team_id}/members/delete", tags=["Teams & Members"], include_in_schema=False)
async def remove_team_member_endpoint(
    team_id: int,
    req: RemoveMemberRequest,
    conn: sqlite3.Connection = Depends(get_db),
    x_actor: str | None = Header(default=None, alias="X-Actor"),
) -> dict:
    """Remove an existing member from the Canva team (`POST /_ajax/profile/brands/members`)
    and synchronize `team_members`, `invites`, and `order_reservations`.
    """
    from worker.canva_client import TeamSnapshot  # noqa: F401 - ensures tools/ on sys.path
    from worker.reconcile import _load_account_cookies
    import invite_lib

    if not (req.user_id and req.user_id.strip()) and not (req.email and req.email.strip()):
        raise HTTPException(status_code=400, detail="missing_user_id_or_email")

    t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if t is None or not t["external_team_id"]:
        raise HTTPException(status_code=404, detail="team_not_found")

    norm_email = req.email.strip().lower() if req.email else None
    target_uid = req.user_id.strip() if req.user_id else None

    if not target_uid and norm_email:
        tm_row = conn.execute(
            "SELECT user_id FROM team_members WHERE team_id = ? AND email = ?",
            (team_id, norm_email),
        ).fetchone()
        if tm_row and tm_row["user_id"]:
            target_uid = tm_row["user_id"]

    if not norm_email and target_uid:
        tm_row = conn.execute(
            "SELECT email FROM team_members WHERE team_id = ? AND user_id = ?",
            (team_id, target_uid),
        ).fetchone()
        if tm_row and tm_row["email"]:
            norm_email = tm_row["email"].strip().lower()

    cookies = _load_account_cookies(conn, int(t["account_id"]))
    status_code, body = invite_lib.remove_member(
        t["external_team_id"],
        cookies,
        user_id=target_uid,
        email=norm_email,
    )
    if status_code != 200 or (isinstance(body, dict) and body.get("type") == "ERROR"):
        raise HTTPException(
            status_code=502 if status_code != 404 else 404,
            detail=body.get("error")
            if isinstance(body, dict) and body.get("error")
            else f"canva_remove_failed_{status_code}",
        )

    now_iso = _now()
    affected_orders: list[str] = []
    with write_txn(conn) as txn:
        if norm_email:
            # Before the delete, so the history row keeps the member's names.
            joined_order = txn.execute(
                "SELECT order_code FROM invites WHERE team_id = ? AND LOWER(TRIM(email)) = ? "
                "AND status = 'joined' ORDER BY id DESC LIMIT 1",
                (team_id, norm_email),
            ).fetchone()
            history.record_in_txn(
                txn,
                action=history.KICKED,
                member_email=norm_email,
                team_id=team_id,
                actor=history.actor_from_header(x_actor) or "api",
                reason="removed_by_admin",
                note=req.reason,
                order_code=joined_order["order_code"] if joined_order else None,
                at=now_iso,
            )
            txn.execute(
                "DELETE FROM team_members WHERE team_id = ? AND email = ?",
                (team_id, norm_email),
            )
            inv_rows = txn.execute(
                "SELECT id, order_code FROM invites WHERE team_id = ? AND LOWER(TRIM(email)) = ? AND status = 'joined'",
                (team_id, norm_email),
            ).fetchall()
            for ir in inv_rows:
                affected_orders.append(ir["order_code"])
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'cancelled',
                           closed_at = ?,
                           last_error = 'removed_from_team',
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now_iso, now_iso, ir["id"]),
                )
        elif target_uid:
            txn.execute(
                "DELETE FROM team_members WHERE team_id = ? AND user_id = ?",
                (team_id, target_uid),
            )

        txn.execute(
            "INSERT INTO audit (account_id, team_id, kind, detail) VALUES (?, ?, 'member_removed', ?)",
            (
                t["account_id"],
                team_id,
                json.dumps(
                    {
                        "user_id": target_uid,
                        "email": norm_email,
                        "affected_orders": affected_orders,
                    }
                ),
            ),
        )
        bump_inventory_revision(txn)

    for oc in affected_orders:
        release_hold(conn, oc, "member_removed")

    roster = _scan_and_cache_team(conn, t)
    t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    return {
        "ok": True,
        "status": "ok",
        "canva_status": status_code,
        "removed_user_id": target_uid,
        "removed_email": norm_email,
        "affected_orders": affected_orders,
        "members_count": len(roster["members"]),
        "free_seats": team_free_seats(conn, t_after),
    }


@router.post("/teams/{team_id}/members/customer", tags=["Teams & Members"])
async def update_team_member_customer(
    team_id: int,
    req: MemberCustomerUpdateRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Set the admin-facing customer name for a member. Local only; Canva is not touched."""
    email_norm = str(req.email).strip().lower()
    name = (req.customer_name or "").strip() or None
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            UPDATE team_members
               SET customer_name = ?, updated_at = ?
             WHERE team_id = ? AND LOWER(TRIM(email)) = ?
            """,
            (name, datetime.now(timezone.utc).isoformat(), team_id, email_norm),
        )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="member_not_found")
    return {"status": "ok", "team_id": team_id, "email": email_norm, "customer_name": name}


@router.post("/teams/{team_id}/members/joined-at", tags=["Teams & Members"])
async def update_team_member_joined_at(
    team_id: int,
    req: MemberJoinedAtUpdateRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Set a member's real join date (checked by an admin). Roster scans keep it.

    An expiry that was computed from the old join date (join + subscription
    days) moves with it, on the member and on the linked order; an expiry the
    admin set to a specific date is kept.
    """
    email_norm = str(req.email).strip().lower()
    tm = conn.execute(
        "SELECT * FROM team_members WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
        (team_id, email_norm),
    ).fetchone()
    if tm is None:
        raise HTTPException(status_code=404, detail="member_not_found")

    joined_dt = req.joined_at if req.joined_at.tzinfo else req.joined_at.replace(tzinfo=timezone.utc)
    if joined_dt > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise HTTPException(status_code=400, detail="joined_at_in_future")
    new_joined = joined_dt.astimezone(timezone.utc).isoformat()
    old_joined = tm["joined_at"] or tm["first_seen_at"]
    sub_days = tm["subscription_days"]
    mem_exp = tm["membership_expires_at"]
    if sub_days and (not mem_exp or mem_exp == compute_membership_expires_at(old_joined, sub_days)):
        mem_exp = compute_membership_expires_at(new_joined, sub_days)

    now_iso = datetime.now(timezone.utc).isoformat()
    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE team_members
               SET joined_at = ?, joined_at_manual = 1, membership_expires_at = ?, updated_at = ?
             WHERE team_id = ? AND LOWER(TRIM(email)) = ?
            """,
            (new_joined, mem_exp, now_iso, team_id, email_norm),
        )
        for ir in txn.execute(
            """
            SELECT id, order_code FROM invites
             WHERE (team_id = ? OR team_id IS NULL OR order_code = ?)
               AND LOWER(TRIM(email)) = ?
               AND status = 'joined'
            """,
            (team_id, tm["order_code"] or "", email_norm),
        ).fetchall():
            txn.execute(
                "UPDATE invites SET joined_at = ?, membership_expires_at = ?, updated_at = ? WHERE id = ?",
                (new_joined, mem_exp, now_iso, ir["id"]),
            )
            txn.execute(
                "UPDATE order_reservations SET membership_expires_at = ?, updated_at = ? WHERE order_code = ?",
                (mem_exp, now_iso, ir["order_code"]),
            )

    return {
        "status": "ok",
        "team_id": team_id,
        "email": email_norm,
        "joined_at": new_joined,
        "membership_expires_at": mem_exp,
    }


@router.post("/teams/{team_id}/members/expiration", tags=["Teams & Members"])
async def update_team_member_expiration(
    team_id: int,
    req: MemberExpirationUpdateRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Set, extend (`extend_days`), or clear (`unlimited=true`) a member's timed subscription
    expiration on `team_id`. Updates `team_members` and any linked `invites` / `order_reservations`.
    """
    t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if t is None:
        raise HTTPException(status_code=404, detail="team_not_found")

    email_norm = str(req.email).strip().lower()
    tm = conn.execute(
        "SELECT * FROM team_members WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
        (team_id, email_norm),
    ).fetchone()
    if tm is None:
        raise HTTPException(status_code=404, detail="member_not_found")

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    sub_days_input = (
        req.subscription_days
        if req.subscription_days is not None
        else req.duration_days
    )

    new_sub_days = tm["subscription_days"]
    new_mem_exp = tm["membership_expires_at"]
    # Members added before the service tracked them may lack joined_at; the
    # first roster sighting is the closest known join time (and what the admin
    # UI shows), so "N days from join" must not silently start from today.
    joined_at = tm["joined_at"] or tm["first_seen_at"] or now_iso

    if req.unlimited or (sub_days_input is not None and sub_days_input == 0):
        new_sub_days = None
        new_mem_exp = None
    elif req.expires_at:
        new_mem_exp = (
            req.expires_at.isoformat()
            if isinstance(req.expires_at, datetime)
            else str(req.expires_at).strip()
        )
    elif req.extend_days is not None:
        new_sub_days = int(new_sub_days or 0) + int(req.extend_days)
        base_iso = new_mem_exp or joined_at or now_iso
        try:
            base_dt = datetime.fromisoformat(base_iso.replace("Z", "+00:00"))
            if base_dt.tzinfo is None:
                base_dt = base_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            base_dt = now_dt
        if base_dt < now_dt:
            base_dt = now_dt
        new_mem_exp = (base_dt + timedelta(days=int(req.extend_days))).isoformat()
    elif sub_days_input is not None and sub_days_input > 0:
        new_sub_days = int(sub_days_input)
        base_iso = joined_at if req.from_joined_at else now_iso
        new_mem_exp = compute_membership_expires_at(base_iso, new_sub_days)
    else:
        raise HTTPException(
            status_code=400,
            detail="provide subscription_days, extend_days, expires_at, or unlimited=true",
        )

    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE team_members
               SET subscription_days = ?,
                   membership_expires_at = ?,
                   updated_at = ?
             WHERE team_id = ? AND LOWER(TRIM(email)) = ?
            """,
            (new_sub_days, new_mem_exp, now_iso, team_id, email_norm),
        )
        inv_rows = txn.execute(
            """
            SELECT id, order_code FROM invites
             WHERE (team_id = ? OR team_id IS NULL OR order_code = ?)
               AND LOWER(TRIM(email)) = ?
               AND status = 'joined'
            """,
            (team_id, tm["order_code"] or "", email_norm),
        ).fetchall()
        for ir in inv_rows:
            txn.execute(
                """
                UPDATE invites
                   SET subscription_days = ?,
                       membership_expires_at = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (new_sub_days, new_mem_exp, now_iso, ir["id"]),
            )
            txn.execute(
                """
                UPDATE order_reservations
                   SET subscription_days = ?,
                       membership_expires_at = ?,
                       updated_at = ?
                 WHERE order_code = ?
                """,
                (new_sub_days, new_mem_exp, now_iso, ir["order_code"]),
            )

    return {
        "status": "ok",
        "team_id": team_id,
        "email": email_norm,
        "order_code": tm["order_code"],
        "subscription_days": new_sub_days,
        "joined_at": joined_at,
        "membership_expires_at": new_mem_exp,
    }


@router.get("/members/expiring", tags=["Teams & Members"])
async def list_expiring_members(
    within_days: int | None = Query(
        default=None,
        ge=0,
        description="Filter members expiring within N days from now (omit to list all timed members).",
    ),
    expired_only: bool = Query(
        default=False,
        description="If true, only return members whose `membership_expires_at <= now`.",
    ),
    team_id: int | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """List all members with timed subscriptions (`membership_expires_at IS NOT NULL`),
    ordered by soonest expiration first, including `days_remaining` and `is_expired`.
    """
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    sql = """
        SELECT tm.*, t.team_name, t.external_team_id, t.pool
          FROM team_members tm
          JOIN teams t ON t.id = tm.team_id
         WHERE tm.membership_expires_at IS NOT NULL
    """
    params: list[object] = []
    if team_id is not None:
        sql += " AND tm.team_id = ?"
        params.append(team_id)
    if expired_only:
        sql += " AND tm.membership_expires_at <= ?"
        params.append(now_iso)
    elif within_days is not None:
        cutoff_iso = (now_dt + timedelta(days=int(within_days))).isoformat()
        sql += " AND tm.membership_expires_at <= ?"
        params.append(cutoff_iso)

    sql += " ORDER BY tm.membership_expires_at ASC, tm.email ASC"
    rows = conn.execute(sql, params).fetchall()

    items = []
    for r in rows:
        exp_iso = r["membership_expires_at"]
        days_rem: float | None = None
        is_exp = False
        if exp_iso:
            try:
                exp_dt = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                delta_sec = (exp_dt - now_dt).total_seconds()
                days_rem = round(delta_sec / 86400.0, 2)
                is_exp = delta_sec <= 0
            except ValueError:
                pass
        items.append(
            {
                "team_id": r["team_id"],
                "team_name": r["team_name"],
                "external_team_id": r["external_team_id"],
                "pool": r["pool"],
                "email": r["email"],
                "user_id": r["user_id"],
                "display_name": r["display_name"],
                "role": r["role"],
                "order_code": r["order_code"],
                "subscription_days": r["subscription_days"],
                "joined_at": r["joined_at"],
                "membership_expires_at": exp_iso,
                "days_remaining": days_rem,
                "is_expired": is_exp,
            }
        )
    return {"members": items, "count": len(items), "as_of": now_iso}


@router.post("/members/expire-sweep", tags=["Teams & Members"])
async def trigger_expire_sweep(
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Immediately scan for and kick any member whose timed subscription (`membership_expires_at <= now`)
    has expired. Also runs automatically on every background worker tick (`run_worker_tick`).
    """
    from worker.canva_client import HttpCanvaClient
    from worker.reconcile import reconcile_expired_memberships

    kicked = reconcile_expired_memberships(conn, HttpCanvaClient())
    return {
        "status": "ok",
        "kicked_count": len(kicked),
        "kicked": kicked,
        "swept_at": _now(),
    }


# =============================================================================
# D. Cookie Sessions (/v1/sessions)
# =============================================================================


@router.get("/sessions", tags=["Sessions"])
async def list_sessions(conn: sqlite3.Connection = Depends(get_db)) -> dict:
    """List Canva Owner/Admin account sessions without ever exposing `storage_state`."""
    rows = conn.execute(
        """
        SELECT id, label, owner_email, owner_name, session_status,
               health, health_note, last_keepalive_at, enabled, updated_at
          FROM accounts
         ORDER BY id ASC
        """
    ).fetchall()
    return {"sessions": [dict(r) for r in rows]}


def _import_session_and_optional_team(
    conn: sqlite3.Connection,
    *,
    raw_cookie: str,
    external_team_id: str | None = None,
    label: str | None = None,
    owner_email: str | None = None,
    owner_name: str | None = None,
    pool: str = "canva_default",
    auto_scan: bool = True,
) -> dict:
    try:
        parsed_cookies = parse_canva_cookies(raw_cookie)
    except CookieValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    detected_brand = parsed_cookies.get("CB") or parsed_cookies.get("CBID")
    if not detected_brand and parsed_cookies.get("CAU"):
        try:
            cau = parsed_cookies["CAU"]
            padded = cau + "=" * (-len(cau) % 4)
            obj = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("B"), str):
                detected_brand = obj["B"]
        except Exception:
            pass

    typed_brand = (external_team_id or "").strip()
    brand_id = typed_brand or detected_brand

    final_label = (label or "").strip()
    if not final_label:
        if brand_id:
            existing_team = conn.execute(
                "SELECT account_id FROM teams WHERE external_team_id = ?", (brand_id,)
            ).fetchone()
            if existing_team and existing_team["account_id"]:
                acc = conn.execute(
                    "SELECT label FROM accounts WHERE id = ?", (existing_team["account_id"],)
                ).fetchone()
                if acc and acc["label"]:
                    final_label = acc["label"]
        if not final_label:
            final_label = (
                f"team_{brand_id}"
                if brand_id
                else f"account_{int(datetime.now(timezone.utc).timestamp())}"
            )

    try:
        res = import_account_session(
            conn,
            label=final_label,
            raw_cookie=raw_cookie,
            owner_email=owner_email,
            owner_name=owner_name,
            from_sheet=False,
        )
    except CookieValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    team_id = None
    rev = None
    now = _now()

    with write_txn(conn) as txn:
        txn.execute(
            "INSERT INTO audit (account_id, kind, detail) VALUES (?, 'session_import', ?)",
            (res["account_id"], json.dumps({"label": final_label, "action": res["action"]})),
        )
        if brand_id:
            cur = txn.execute(
                """
                INSERT INTO teams
                    (account_id, external_team_id, team_name, pool,
                     sheet_enabled, ops_paused, health, profile_synced_at, updated_at)
                VALUES (?, ?, ?, ?, 1, 0, 'ok', ?, ?)
                ON CONFLICT(external_team_id) WHERE external_team_id IS NOT NULL DO UPDATE SET
                    account_id = excluded.account_id,
                    team_name = COALESCE(teams.team_name, excluded.team_name),
                    pool = excluded.pool,
                    sheet_enabled = 1,
                    health = 'ok',
                    profile_synced_at = excluded.profile_synced_at,
                    updated_at = excluded.updated_at
                RETURNING id
                """,
                (
                    res["account_id"],
                    brand_id,
                    owner_name or final_label,
                    pool or "canva_default",
                    now,
                    now,
                ),
            )
            team_id = cur.fetchone()[0]
            rev = bump_inventory_revision(txn)

    scan_summary = None
    if auto_scan and team_id and brand_id:
        try:
            t_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            _scan_and_cache_team(conn, t_row)
            t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            scan_summary = {
                "team_name": t_after["team_name"],
                "capacity_detected": t_after["capacity_detected"],
                "members_count": t_after["members_count"],
                "pending_count": t_after["pending_count"],
                "free_seats": team_free_seats(conn, t_after),
            }
        except Exception as exc:
            scan_summary = {"scan_error": str(exc)}

    return {
        "status": "ok",
        "account_id": res["account_id"],
        "action": res["action"],
        "detected_brand_id": res.get("detected_brand_id") or brand_id,
        "team_id": team_id,
        "external_team_id": brand_id,
        "inventory_revision": rev,
        "team_scan": scan_summary,
    }


@router.post("/sessions/import", tags=["Sessions"])
async def import_session_endpoint(
    req: SessionImportRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    return _import_session_and_optional_team(
        conn,
        raw_cookie=req.raw_cookie,
        external_team_id=req.external_team_id,
        label=req.label,
        owner_email=req.owner_email,
        owner_name=req.owner_name,
        pool=req.pool,
        auto_scan=req.auto_scan,
    )


@router.post("/sessions/import-form", tags=["Sessions"])
async def import_session_form_endpoint(
    raw_cookie: str = Form(...),
    external_team_id: str | None = Form(default=None),
    label: str | None = Form(default=None),
    owner_email: str | None = Form(default=None),
    owner_name: str | None = Form(default=None),
    pool: str = Form(default="canva_default"),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Form-based import so raw cookies containing `"` never break JSON."""
    return _import_session_and_optional_team(
        conn,
        raw_cookie=raw_cookie,
        external_team_id=external_team_id,
        label=label,
        owner_email=owner_email,
        owner_name=owner_name,
        pool=pool,
        auto_scan=True,
    )


@router.post("/sessions/{account_id}/pause-all-teams", tags=["Sessions"])
async def pause_all_account_teams(
    account_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    teams = conn.execute(
        "SELECT * FROM teams WHERE account_id = ?", (account_id,)
    ).fetchall()
    if not teams:
        raise HTTPException(status_code=404, detail="no_teams_for_account")

    now = _now()
    pools = sorted({t["pool"] for t in teams})
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE teams SET ops_paused = 1, updated_at = ? WHERE account_id = ?",
            (now, account_id),
        )
        revision = bump_inventory_revision(txn)
        txn.execute(
            "INSERT INTO audit (account_id, kind, detail) VALUES (?, 'pause_all_teams', ?)",
            (account_id, json.dumps({"team_ids": [t["id"] for t in teams]})),
        )

    for pool in pools:
        outbox.emit(
            conn,
            EventType.INVENTORY_CHANGED,
            f"ACC-{account_id}",
            pool=pool,
            detail={
                "pool": pool,
                "inventory_revision": revision,
                "reason": "ops_paused",
            },
        )
    return {
        "account_id": account_id,
        "paused_teams": len(teams),
        "inventory_revision": revision,
    }


# =============================================================================
# E. Real-Time Event Stream (/v1/events)
# =============================================================================


@router.get("/events", response_model=EventsResponse, tags=["Events"])
async def get_events(
    after: int = Query(...),
    limit: int = Query(100),
    x_canva_ack_seq: str | None = Header(default=None, alias="X-Canva-Ack-Seq"),
    conn: sqlite3.Connection = Depends(get_db),
) -> EventsResponse:
    try:
        EventsQuery(after=after, limit=limit)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    if x_canva_ack_seq is not None:
        try:
            ack_val = int(x_canva_ack_seq)
            if ack_val < 0:
                raise ValueError("negative ack seq")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid X-Canva-Ack-Seq") from exc
        outbox.set_ack_seq(conn, ack_val)

    events = outbox.pull(conn, after=after, limit=limit)
    return EventsResponse(events=events)
