"""Service -> Bot event envelope + enums shared by both sides.

Wire contract only. No business logic here.
"""

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class InviteStatus(str, Enum):
    """Public status of an invite, as returned in API responses."""

    QUEUED = "queued"
    INVITING = "inviting"
    INVITED = "invited"
    REVOKING = "revoking"
    JOINED = "joined"
    EXPIRED = "expired"
    VANISHED = "vanished"
    CANCELLED = "cancelled"
    FAILED = "failed"
    CLOSED = "closed"


class EventType(str, Enum):
    INVITE_SENT = "invite.sent"
    INVITE_JOINED = "invite.joined"
    INVITE_EXPIRED = "invite.expired"
    INVITE_VANISHED = "invite.vanished"
    INVITE_WAITING_CAPACITY = "invite.waiting_capacity"
    INVITE_CANCELLED = "invite.cancelled"
    INVITE_FAILED = "invite.failed"
    MEMBERSHIP_CLOSED = "membership.closed"
    INVENTORY_CHANGED = "inventory.changed"
    ADMIN_ALERT = "admin.alert"


class FailureReason(str, Enum):
    """Values for detail.reason on an invite.failed event."""

    ALREADY_MEMBER = "already_member"
    EMAIL_ACTIVE = "email_active"
    MAX_ATTEMPTS = "max_attempts"
    WORKER_ERROR = "worker_error"
    SESSION_ERROR = "session_error"
    MANUAL_INTERVENTION = "manual_intervention"
    ORDER_BUSY = "order_busy"


class HoldState(str, Enum):
    """Reservation lifecycle state."""

    HELD = "held"
    RELEASED = "released"
    FULFILLED = "fulfilled"


class Role(str, Enum):
    """Canva team role. B = member, C = brand designer."""

    MEMBER = "B"
    BRAND_DESIGNER = "C"


class Event(BaseModel):
    """Service -> Bot event envelope.

    For invite.cancelled from a tombstone BEFORE first accept: attempt,
    invite_round, email may be null; pool and order_code are still
    required; detail should carry hold_state="released" and
    release_reason="cancelled_before_accept". Nulls are allowed, not
    rejected.

    For invite.failed: detail["reason"] should be a FailureReason value.
    Not enforced as a nested model to keep the envelope flat.
    """

    seq: int
    event_id: str
    type: EventType
    order_code: str
    attempt: int | None
    invite_round: int | None
    email: str | None
    pool: str
    team_ref: str | None
    expires_at: datetime | None
    hold_deadline_at: datetime | None
    detail: dict = Field(default_factory=dict)
    at: datetime


class EventsResponse(BaseModel):
    events: list[Event]
