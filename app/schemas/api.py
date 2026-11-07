"""Bot & Operational Client -> Service request/response bodies.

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
    run_immediately: bool = False
    role: str | None = Field(
        default=None, pattern=r"^[BC]$", description="Vai trò Canva khi mời: B = Member, C = Designer."
    )
    subscription_days: int | None = Field(
        default=None,
        ge=0,
        description="Số ngày sử dụng tính từ lúc user vào team (joined_at). 0 = vô thời hạn. Để trống = theo CANVA_DEFAULT_SUBSCRIPTION_DAYS (0/trống = vô thời hạn).",
    )
    duration_days: int | None = Field(
        default=None,
        ge=0,
        description="Alias của subscription_days.",
    )


class SessionImportRequest(BaseModel):
    """POST /v1/sessions/import body."""

    label: str | None = None
    raw_cookie: str
    external_team_id: str | None = None
    owner_email: str | None = None
    owner_name: str | None = None
    pool: str = "canva_default"
    auto_scan: bool = True


class TeamPoolUpdateRequest(BaseModel):
    """POST /v1/teams/{team_id}/pool body: move a team to another pool (shop)."""

    pool: str = Field(min_length=1, max_length=64)


class OpsPauseRequest(BaseModel):
    """POST /v1/teams/{team_id}/ops-pause body."""

    ops_paused: bool
    reason: str | None = None


class TeamCreateRequest(BaseModel):
    """POST /v1/teams body."""

    account_id: int
    external_team_id: str
    team_name: str
    pool: str = "canva_default"
    capacity_detected: int = 50
    sheet_enabled: bool = True


class DirectTeamInviteRequest(BaseModel):
    """POST /v1/teams/{team_id}/invite JSON body."""

    email: EmailStr
    order_code: str | None = None
    role: str = Field(default="B", pattern=r"^[BC]$", description="B = Member, C = Designer.")
    subscription_days: int | None = Field(default=None, ge=0)
    duration_days: int | None = Field(default=None, ge=0)


class MemberCustomerUpdateRequest(BaseModel):
    """POST /v1/teams/{team_id}/members/customer body. Stored locally only."""

    email: str
    customer_name: str | None = Field(
        default=None,
        max_length=200,
        description="Tên khách hàng để admin nhận biết. Để trống/null = xoá.",
    )


class MemberJoinedAtUpdateRequest(BaseModel):
    """POST /v1/teams/{team_id}/members/joined-at body: the real join date an admin checked."""

    email: str
    joined_at: datetime = Field(description="Ngày tham gia thật (ISO-8601, có múi giờ).")


class HistoryDeleteRequest(BaseModel):
    """POST /v1/history/delete body: either explicit ids or everything."""

    ids: list[int] | None = Field(default=None, max_length=1000)
    all: bool = False


class MemberExpirationUpdateRequest(BaseModel):
    """POST /v1/teams/{team_id}/members/expiration body."""

    email: str
    subscription_days: int | None = Field(
        default=None,
        ge=0,
        description="Đặt thời hạn N ngày tính từ joined_at (hoặc từ hiện tại nếu from_joined_at=False). Đặt 0 để thành vĩnh viễn.",
    )
    duration_days: int | None = Field(default=None, ge=0)
    extend_days: int | None = Field(
        default=None,
        ge=1,
        description="Cộng thêm N ngày vào hạn hiện tại (hoặc tính từ hiện tại nếu chưa có hạn / đã quá hạn).",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="Đặt trực tiếp thời điểm hết hạn (UTC ISO-8601).",
    )
    from_joined_at: bool = Field(
        default=True,
        description="Nếu dùng subscription_days: True = tính từ lúc user vào team (joined_at), False = tính từ thời điểm hiện tại.",
    )
    unlimited: bool = Field(
        default=False,
        description="True = xoá giới hạn ngày (thành viên vĩnh viễn, không tự động kick).",
    )


class OrderExtendRequest(BaseModel):
    """POST /v1/invites/{order_code}/extend body."""

    subscription_days: int | None = Field(default=None, ge=0)
    duration_days: int | None = Field(default=None, ge=0)
    extend_days: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None
    from_joined_at: bool = True
    unlimited: bool = False


class ManualResolveRequest(BaseModel):
    """POST /v1/invites/{order_code}/resolve body."""

    resolution: str  # "joined" | "not_joined_expired"
    note: str | None = None


class DeletePendingRequest(BaseModel):
    """POST /v1/teams/{team_id}/pending/delete body."""

    email: str


class RemoveMemberRequest(BaseModel):
    """POST /v1/teams/{team_id}/members/remove body."""

    user_id: str | None = None
    email: str | None = None
    reason: str | None = Field(
        default=None, max_length=500, description="Lý do kick, lưu vào lịch sử thành viên."
    )


class InviteCreateResponse(BaseModel):
    status: InviteStatus
    service_accepted_at: datetime | None
    accepted_revision: int | None
    wait_reason: str | None
    subscription_days: int | None = None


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
    subscription_days: int | None = None
    membership_expires_at: datetime | None = None


class InviteDetailResponse(BaseModel):
    """GET /invites/{order_code} response."""

    order_code: str
    status: InviteStatus
    attempt: int | None
    invite_round: int | None
    email: str | None
    pool: str
    subscription_days: int | None = None
    joined_at: datetime | None = None
    membership_expires_at: datetime | None = None
    reservation: ReservationView
    history: list[dict]


class ReinviteRequest(BaseModel):
    """POST /invites/{order_code}/reinvite body."""

    email: EmailStr
    attempt: int = Field(ge=1)
    subscription_days: int | None = Field(default=None, ge=1)
    duration_days: int | None = Field(default=None, ge=1)


class CancelRequest(BaseModel):
    """POST /invites/{order_code}/cancel body."""

    pool: str


class EventsQuery(BaseModel):
    """GET /events?after=<seq>&limit=100 query params."""

    after: int = Field(ge=0)
    limit: int = Field(default=100, ge=1, le=100)


class HealthDatabaseStats(BaseModel):
    """Chi tiết trạng thái kết nối và số liệu thống kê trong SQLite Database."""

    connected: bool = Field(description="True nếu kết nối SQLite WAL hoạt động bình thường.")
    inventory_revision: int = Field(
        default=1, description="Phiên bản tồn kho hiện tại (tăng mỗi khi ghế thay đổi)."
    )
    accounts_total: int = Field(default=0, description="Tổng số tài khoản Canva đã nạp.")
    accounts_healthy: int = Field(
        default=0, description="Số tài khoản Canva đang bật (enabled=1) và health='ok'."
    )
    teams_total: int = Field(default=0, description="Tổng số Team Canva trong hệ thống.")
    teams_sellable: int = Field(
        default=0,
        description="Số Team đang mở bán (sheet_enabled=1, ops_paused=0, health='ok').",
    )
    active_invites_queued: int = Field(
        default=0, description="Số đơn hàng đang xếp hàng chờ Worker gửi lời mời."
    )
    active_invites_invited: int = Field(
        default=0, description="Số lời mời đã gửi trên Canva và đang chờ khách bấm Accept."
    )
    outbox_latest_seq: int = Field(
        default=0, description="Sequence ID mới nhất trong bảng sự kiện outbox."
    )
    outbox_acked_seq: int = Field(
        default=0, description="Sequence ID gần nhất đã được Bot/Consumer xác nhận (ACK)."
    )


class HealthStockSnapshot(BaseModel):
    """Thông tin nhanh số ghế trống khả dụng của Pool được truy vấn."""

    pool: str = Field(description="Tên pool kiểm tra (mặc định: 'canva_default').")
    available_seats: int = Field(
        default=0, description="Số lượng ghế trống thực tế có thể nhận đơn ngay."
    )
    inventory_revision: int = Field(
        default=1, description="Inventory revision tương ứng tại thời điểm đọc."
    )


class HealthITokenStatus(BaseModel):
    """Trạng thái của dịch vụ cấp I-Token (reCAPTCHA / Castle browser sidecar)."""

    configured_url: str = Field(description="URL cấu hình của I-Token microservice.")
    status: str = Field(
        description="Trạng thái kiểm tra: 'skipped' (không bật check_itoken), 'ok', hoặc 'unreachable'."
    )


class HealthIntegrationGuide(BaseModel):
    """Thông tin hướng dẫn đấu nối nhanh dành cho các Repo vệ tinh (WebUI, Telegram Bot, Shop Backend)."""

    base_path: str = Field(default="/v1", description="Base path cho toàn bộ REST API.")
    docs_url: str = Field(default="/docs", description="Đường dẫn tài liệu Swagger UI tương tác.")
    openapi_url: str = Field(default="/openapi.json", description="Đường dẫn OpenAPI 3.1 JSON schema.")
    auth_methods: list[str] = Field(
        description="Các phương thức xác thực được hỗ trợ cho các endpoint bảo vệ dưới /v1/*."
    )
    core_endpoints: dict[str, str] = Field(
        description="Danh sách các endpoint cốt lõi để các dịch vụ khác đấu nối."
    )


class HealthCheckResponse(BaseModel):
    """GET /v1/health & GET /v1/healthz response.

    Dùng để:
    1. Kiểm tra sức khỏe toàn diện của dịch vụ (API, SQLite DB, Worker queue, Accounts, Teams, Stock).
    2. Làm điểm khám phá dịch vụ (Service Discovery) cho các repo WebUI, Telegram Bot, hoặc Shop Backend.
    """

    status: str = Field(description="Trạng thái tổng thể của dịch vụ: 'ok' hoặc 'degraded'.")
    service: str = Field(default="vhps-canva-service", description="Tên định danh của dịch vụ.")
    version: str = Field(default="1.0.0", description="Phiên bản hợp đồng API hiện tại.")
    timestamp: datetime = Field(description="Thời điểm máy chủ phản hồi (UTC ISO-8601).")
    api: str = Field(default="ok", description="Trạng thái tầng HTTP FastAPI ('ok').")
    worker: str = Field(description="Trạng thái tầng Reconcile/Invite Worker ('ok' | 'unknown').")
    sheets: str = Field(description="Trạng thái tầng đồng bộ Sheets ('ok' | 'unknown').")
    accounts: str = Field(description="Trạng thái kho tài khoản Canva ('ok' | 'empty').")
    teams: str = Field(description="Trạng thái kho Team Canva ('ok' | 'empty').")
    database: HealthDatabaseStats = Field(description="Chi tiết thống kê trong SQLite Database.")
    stock: HealthStockSnapshot = Field(description="Số lượng ghế trống khả dụng của Pool.")
    itoken_service: HealthITokenStatus = Field(description="Trạng thái kết nối tới I-Token sidecar.")
    integration_guide: HealthIntegrationGuide = Field(
        description="Chỉ dẫn đấu nối nhanh cho các repo bên ngoài."
    )
