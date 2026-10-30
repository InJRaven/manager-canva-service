"""Bot -> Service internal API routes (:8080, /v1).

All routes here sit behind HMAC auth (router-level dependency) and delegate
to the SQLite-backed service layer (`app.service.stock`, `app.service.invites`,
`app.service.outbox`).
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import ValidationError

from app.api.auth import require_hmac_auth
from app.db.connection import connect
from app.db.migrate import apply_schema
from app.schemas.api import (
    CancelRequest,
    EventsQuery,
    InviteCreateRequest,
    InviteCreateResponse,
    InviteDetailResponse,
    ReinviteRequest,
    ReservationView,
    StockResponse,
)
from app.schemas.events import EventsResponse, HoldState, InviteStatus
from app.service import invites, outbox, stock
from app.service.invites import (
    AdmissionError,
    AlreadyJoined,
    AlreadyMember,
    EmailActive,
    IdempotencyConflict,
    OrderClosed,
    PreconditionFailed,
)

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


@router.get("/stock", response_model=StockResponse)
async def get_stock(
    pool: str = Query(...),
    conn: sqlite3.Connection = Depends(get_db),
) -> StockResponse:
    available, revision = stock.pool_available(conn, pool)
    return StockResponse(
        available=available,
        as_of=datetime.now(UTC),
        inventory_revision=max(1, revision),
    )


@router.get("/teams")
async def get_teams(
    pool: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict:
    query = """
        SELECT id, account_id, external_team_id, team_name, pool,
               capacity_detected, capacity_override, members_count, pending_count,
               sheet_enabled, ops_paused, health, profile_synced_at
          FROM teams
         WHERE sheet_enabled = 1 AND ops_paused = 0 AND health = 'ok'
    """
    params = []
    if pool:
        query += " AND pool = ?"
        params.append(pool)
    query += " ORDER BY id ASC"

    rows = conn.execute(query, params).fetchall()
    teams = []
    for r in rows:
        teams.append({
            "id": r["id"],
            "external_team_id": r["external_team_id"],
            "team_name": r["team_name"],
            "pool": r["pool"],
            "capacity": r["capacity_override"] or r["capacity_detected"],
            "members_count": r["members_count"] or 0,
            "pending_count": r["pending_count"] or 0,
            "free_seats": stock.team_free_seats(conn, r),
            "profile_synced_at": r["profile_synced_at"],
        })
    return {"teams": teams}


@router.post("/invites", response_model=InviteCreateResponse)
async def create_invite(
    req: InviteCreateRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> InviteCreateResponse:
    email_norm = str(req.email).strip().lower()
    try:
        result = invites.admit(
            conn,
            order_code=req.order_code,
            email=email_norm,
            attempt=req.attempt,
            pool=req.pool,
            user_ref=req.user_ref,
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

    return InviteCreateResponse(
        status=InviteStatus(result["status"]),
        service_accepted_at=result["service_accepted_at"],
        accepted_revision=result["accepted_revision"],
        wait_reason=result["wait_reason"],
    )


@router.get("/invites/{order_code}", response_model=InviteDetailResponse)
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
        reservation=ReservationView(
            hold_state=HoldState(res["hold_state"]),
            hold_reason=res["hold_reason"],
            hold_deadline_at=res["hold_deadline_at"],
            accepted_revision=res["accepted_revision"],
            team_ref=team_ref,
            release_reason=res["release_reason"],
        ),
        history=detail["history"],
    )


@router.post("/invites/{order_code}/reinvite", response_model=InviteCreateResponse)
async def reinvite(
    order_code: str,
    req: ReinviteRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> InviteCreateResponse:
    existing = invites.get_detail(conn, order_code)
    if existing is None:
        raise HTTPException(status_code=404, detail="not_found")

    email_norm = str(req.email).strip().lower()
    try:
        result = invites.reinvite(
            conn,
            order_code=order_code,
            email=email_norm,
            attempt=req.attempt,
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

    return InviteCreateResponse(
        status=InviteStatus(result["status"]),
        service_accepted_at=result["service_accepted_at"],
        accepted_revision=result["accepted_revision"],
        wait_reason=result["wait_reason"],
    )


@router.post("/invites/{order_code}/cancel", response_model=InviteCreateResponse)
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


@router.get("/events", response_model=EventsResponse)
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
