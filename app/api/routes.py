"""Bot -> Service internal API routes (P1: contract + skeleton).

All routes here sit behind HMAC auth (router-level dependency). Handlers
are thin; every stubbed decision is marked `# STUB:`. Real persistence
and business logic land in a later phase.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError

from app.api.auth import require_hmac_auth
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

router = APIRouter(dependencies=[Depends(require_hmac_auth)])


class _StubStore:
    """In-memory stand-in for the real DB. Not thread-safe; fine for P1."""

    def __init__(self) -> None:
        self.invites: dict[str, InviteDetailResponse] = {}
        # (order_code, attempt) -> (email, pool, InviteCreateResponse)
        self.idempotency: dict[tuple[str, int], tuple[str, str, InviteCreateResponse]] = {}


# STUB: module-level singleton stub store, swapped for a real DB layer later.
_store = _StubStore()


@router.get("/stock", response_model=StockResponse)
async def get_stock(pool: str = Query(...)) -> StockResponse:
    # STUB: no real inventory tracking yet; always report empty stock.
    return StockResponse(available=0, as_of=datetime.now(UTC), inventory_revision=1)


@router.post("/invites", response_model=InviteCreateResponse)
async def create_invite(req: InviteCreateRequest) -> InviteCreateResponse:
    key = (req.order_code, req.attempt)
    existing = _store.idempotency.get(key)
    if existing is not None:
        email, pool, response = existing
        # STUB: idempotency match is (order_code, attempt) + email + pool only.
        if email == req.email and pool == req.pool:
            return response
        raise HTTPException(status_code=409, detail="idempotency_conflict")

    response = InviteCreateResponse(
        status=InviteStatus.QUEUED,
        service_accepted_at=datetime.now(UTC),
        accepted_revision=1,
        wait_reason=None,
    )
    _store.idempotency[key] = (req.email, req.pool, response)

    # STUB: first accept always creates a fresh HELD reservation; reinvite
    # attempts against the same order are not merged into history yet.
    _store.invites[req.order_code] = InviteDetailResponse(
        order_code=req.order_code,
        status=response.status,
        attempt=req.attempt,
        invite_round=1,
        email=req.email,
        pool=req.pool,
        reservation=ReservationView(
            hold_state=HoldState.HELD,
            hold_reason=None,
            hold_deadline_at=None,
            accepted_revision=1,
            team_ref=None,
            release_reason=None,
        ),
        history=[],
    )
    return response


@router.get("/invites/{order_code}", response_model=InviteDetailResponse)
async def get_invite(order_code: str) -> InviteDetailResponse:
    detail = _store.invites.get(order_code)
    if detail is None:
        raise HTTPException(status_code=404, detail="not_found")
    return detail


@router.post("/invites/{order_code}/reinvite", response_model=InviteCreateResponse)
async def reinvite(order_code: str, req: ReinviteRequest) -> InviteCreateResponse:
    detail = _store.invites.get(order_code)
    if detail is None:
        raise HTTPException(status_code=404, detail="not_found")

    # STUB: always echoes queued; no real re-send / round bump logic yet.
    response = InviteCreateResponse(
        status=InviteStatus.QUEUED,
        service_accepted_at=datetime.now(UTC),
        accepted_revision=detail.reservation.accepted_revision,
        wait_reason=None,
    )
    return response


@router.post("/invites/{order_code}/cancel", response_model=InviteCreateResponse)
async def cancel_invite(order_code: str, req: CancelRequest) -> InviteCreateResponse:
    detail = _store.invites.get(order_code)
    if detail is None:
        raise HTTPException(status_code=404, detail="not_found")

    # STUB: cancel is idempotent -- re-cancelling an already-cancelled
    # order just re-returns the cancelled response, no error.
    detail.status = InviteStatus.CANCELLED
    detail.reservation = ReservationView(
        hold_state=HoldState.RELEASED,
        hold_reason=None,
        hold_deadline_at=None,
        accepted_revision=detail.reservation.accepted_revision,
        team_ref=detail.reservation.team_ref,
        release_reason="cancelled",
    )
    _store.invites[order_code] = detail

    return InviteCreateResponse(
        status=InviteStatus.CANCELLED,
        service_accepted_at=datetime.now(UTC),
        accepted_revision=detail.reservation.accepted_revision,
        wait_reason=None,
    )


@router.get("/events", response_model=EventsResponse)
async def get_events(after: int = Query(...), limit: int = Query(100)) -> EventsResponse:
    # STUB: re-validate through EventsQuery so bounds (1<=limit<=100,
    # after>=0) stay defined in one place (the schema), not duplicated here.
    try:
        EventsQuery(after=after, limit=limit)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    # STUB: no event log yet; always empty.
    return EventsResponse(events=[])
