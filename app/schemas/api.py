"""Bot -> Service request/response bodies.

Wire contract only. No business logic here.
"""

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.schemas.events import HoldState, InviteStatus


class StockResponse(BaseModel):
    """GET /stock?pool=... response.

    inventory_revision must be read in the same DB snapshot as available.
    """

    available: int
    as_of: datetime
    inventory_revision: int


class InviteCreateRequest(BaseModel):
    """POST /invites body.

    attempt is the email-submit idempotency key (NOT a reinvite counter).
    pool default concept is "canva_default" (caller decides the literal
    default; not hardcoded here since callers may use multiple pools).
    """

    order_code: str
    email: EmailStr
    attempt: int = Field(ge=1)
    user_ref: str | None = None
    pool: str


class InviteCreateResponse(BaseModel):
    status: InviteStatus
    service_accepted_at: datetime | None
    accepted_revision: int | None
    wait_reason: str | None


class ReservationView(BaseModel):
    """Current reservation/hold state for an invite.

    A tombstone (released, pre-accept cancellation) is still representable:
    hold_state=released with the other fields null.
    """

    hold_state: HoldState
    hold_reason: str | None
    hold_deadline_at: datetime | None
    accepted_revision: int | None
    team_ref: str | None
    release_reason: str | None


class InviteDetailResponse(BaseModel):
    """GET /invites/{order_code} response."""

    order_code: str
    status: InviteStatus
    attempt: int | None
    invite_round: int | None
    email: str | None
    pool: str
    reservation: ReservationView
    history: list[dict]


class ReinviteRequest(BaseModel):
    """POST /invites/{order_code}/reinvite body."""

    email: EmailStr
    attempt: int = Field(ge=1)


class CancelRequest(BaseModel):
    """POST /invites/{order_code}/cancel body."""

    pool: str


class EventsQuery(BaseModel):
    """GET /events?after=<seq>&limit=100 query params."""

    after: int = Field(ge=0)
    limit: int = Field(default=100, ge=1, le=100)
