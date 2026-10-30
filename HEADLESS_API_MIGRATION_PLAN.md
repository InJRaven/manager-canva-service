# Kế Hoạch Chuyển Đổi Sang Pure Headless API Service (`vhps-canva-service`)

Tài liệu này quy định lộ trình và đặc tả kỹ thuật sau khi tách biệt hoàn toàn **Giao diện Quản trị (WebUI)** và **Telegram Bot** ra khỏi repo `vhps-canva-service`, biến repo này thành một **Core Headless REST API & Worker Service** thuần túy.

---

## 1. Kiến Trúc Đích (Target Architecture — Đã Hoàn Tất)

```
┌──────────────────────────┐       ┌──────────────────────────┐       ┌──────────────────────────┐
│   Repo 2: Admin WebUI    │       │   Repo 3: Telegram Bot   │       │  Backend Web Bán Hàng    │
│  (Next.js / React SPA)   │       │   (Aiogram / Telethon)   │       │ (Node.js / Laravel / Py) │
└────────────┬─────────────┘       └────────────┬─────────────┘       └────────────┬─────────────┘
             │                                  │                                  │
             │        REST API (/v1/*)          │   X-API-Key / Bearer / HMAC      │
             └──────────────────────────────────┼──────────────────────────────────┘
                                                ▼
                      ┌───────────────────────────────────────────────────┐
                      │         Repo 1: vhps-canva-service (:8080)        │
                      │         (Pure Headless Core API & Worker)         │
                      ├───────────────────────────────────────────────────┤
                      │ • FastAPI (/v1/health, /v1/stock, /v1/invites...) │
                      │ • Reconcile & Invite Worker (Castle B/F + HTTP)   │
                      │ • SQLite WAL DB (accounts, teams, invites, outbox)│
                      │ • I-Token Sidecar (:8787 /mint-i)                 │
                      └───────────────────────────────────────────────────┘
```

### Lợi ích khi tách repo:
1. **Độc lập triển khai (Independent Deployment):** Sửa giao diện WebUI hoặc đổi kịch bản câu chữ Telegram Bot không bao giờ làm gián đoạn Core API hay Worker đang gửi lời mời Canva.
2. **Bảo mật & Phân quyền rõ ràng:** Core Service chỉ mở duy nhất cổng `:8080` với xác thực `X-API-Key` / `Authorization: Bearer` / `HMAC-SHA256`. Cookie Canva (`storage_state`) được mã hóa tuyệt đối bên trong Core DB và không bao giờ lộ ra ngoài.
3. **Chuẩn hóa Hợp đồng Giao tiếp (Single OpenAPI Contract):** Mọi client (WebUI, Telegram Bot, Shop Backend) đều dùng chung hệ thống endpoint `/v1/*` có tài liệu Swagger (`/docs`) và schema Pydantic rõ ràng.

---

## 2. Kiểm Kê Thành Phần: Đã Xóa Bỏ vs. Đã Chuẩn Hóa Vào `/v1`

### 2.1. Các thành phần đã XÓA khỏi repo `vhps-canva-service`
| Thành phần trước đây | Vị trí cũ | Trạng thái |
|---|---|---|
| Giao diện React / HTML (`_ADMIN_HTML`) | `admin_ui/app.py` | **Đã xóa** — Chuyển sang **Repo WebUI riêng**. |
| `TelegramBotEngine` & thư mục `telegram_bot/` | `admin_ui/app.py`, `telegram_bot/` | **Đã xóa** — Chuyển sang **Repo Telegram Bot riêng**. |
| Các route `/admin/telegram/*`, `/admin/api/proxy` | `admin_ui/app.py` | **Đã xóa** — Không còn cần thiết khi WebUI & Bot chạy độc lập. |
| Thư mục `design-system/` | `design-system/` | **Đã xóa** — Thuộc về thiết kế giao diện WebUI. |
| Service `canva-admin` (`:8081`) | `docker-compose.yml`, `Dockerfile` | **Đã xóa** — Gộp toàn bộ API quản trị vào cổng `:8080` (`/v1`). |

### 2.2. Hệ thống Endpoint `/v1/*` trong `app/api/routes.py`

#### A. Nhóm Health & Discovery (Không cần Auth)
- `GET /v1/health` (và alias `GET /v1/healthz`): Kiểm tra trạng thái sống của API, SQLite DB, số lượng Account/Team khả dụng, tồn kho ghế trống (`available_seats`), tiến độ Outbox Event Stream và trạng thái I-Token sidecar.

#### B. Nhóm Kho Ghế & Đơn Hàng Lời Mời (`/v1/stock`, `/v1/invites`)
- `GET /v1/stock?pool=canva_default`: Kiểm tra số ghế trống khả dụng và `inventory_revision`.
- `POST /v1/invites`: Tiếp nhận đơn hàng mới, giữ ghế và đưa vào hàng đợi (hỗ trợ thêm cờ `run_immediately: bool = False` để kích hoạt gửi lời mời ngay lập tức cho luồng WebUI/Bot).
- `GET /v1/invites`: Danh sách đơn hàng (hỗ trợ lọc `status`, `pool`, `q`, `limit`, `reveal=true/false` hoặc `reveal_email=true/false` — phục vụ bảng đơn hàng trên WebUI).
- `GET /v1/invites/{order_code}`: Tra cứu chi tiết đơn hàng, trạng thái giữ ghế (`reservation`) và lịch sử các lần thử (`history`).
- `POST /v1/invites/{order_code}/reinvite`: Yêu cầu gửi lại thư mời Canva cho đơn hàng.
- `POST /v1/invites/{order_code}/cancel`: Hủy đơn hàng và giải phóng ghế giữ.
- `POST /v1/invites/{order_code}/resolve`: Admin xác nhận thủ công trạng thái đơn (`joined` hoặc `not_joined_expired`).

#### C. Nhóm Quản Lý Team & Thành Viên (`/v1/teams`)
- `GET /v1/teams`: Danh sách các Team Canva (hỗ trợ `?pool=...&include_inactive=true&include_roster=true`).
- `POST /v1/teams`: Tạo mới hoặc cập nhật thông tin Team.
- `POST /v1/teams/scan-all`: Quét đồng bộ trực tiếp toàn bộ Team từ Canva (`capacity_detected`, `members`, ngày tham gia lịch sử `joined_at`, `pending`).
- `POST /v1/teams/{team_id}/scan`: Quét đồng bộ trực tiếp 1 Team chỉ định từ Canva.
- `GET /v1/teams/{team_id}/roster` (và alias `GET /v1/teams/{team_id}/members`): Lấy danh sách chi tiết `members` (gồm `email`, `user_id`, `display_name`, `role`, `joined_at`, `order_code`) và `pending` invitations.
- `POST /v1/teams/{team_id}/ops-pause`: Tạm dừng (`ops_paused=true`) hoặc mở bán lại (`ops_paused=false`) một Team.
- `POST /v1/teams/{team_id}/invite`: Mời trực tiếp một email vào đúng Team chỉ định (`team_id`).
- `POST /v1/teams/{team_id}/members/remove` (và alias `/delete`): Xóa thành viên khỏi Team Canva (`POST /_ajax/profile/brands/members`), xóa khỏi `team_members`, hủy đơn `joined` tương ứng và giải phóng ghế trống.
- `POST /v1/teams/{team_id}/pending/delete`: Thu hồi lời mời đang chờ (`pending`) trực tiếp trên Canva.

#### D. Nhóm Quản Lý Tài Khoản Cookie Canva (`/v1/sessions`)
- `GET /v1/sessions`: Danh sách các tài khoản Canva Owner/Admin đã nạp (không bao giờ trả về chuỗi cookie `storage_state`).
- `POST /v1/sessions/import`: Nạp chuỗi Raw Cookie (hoặc JSON cookie), tự động bóc tách Brand ID (`CB` / `CAU`), tự tạo Team và quét đồng bộ sức chứa + danh sách thành viên ngay lập tức.
- `POST /v1/sessions/import-form`: Nạp Cookie Canva hoặc file cookie qua `multipart/form-data` / `application/x-www-form-urlencoded`.
- `POST /v1/sessions/{account_id}/pause-all-teams`: Tạm dừng khẩn cấp toàn bộ Team thuộc tài khoản chỉ định.

#### E. Nhóm Đồng Bộ Sự Kiện Thời Gian Thực (`/v1/events`)
- `GET /v1/events?after=0&limit=100`: Luồng sự kiện Outbox (`invite.accepted`, `invite.sent`, `invite.joined`, `invite.expired`, `invite.failed`, `inventory.changed`) để **Repo Telegram Bot** hoặc **Backend Bán Hàng** lắng nghe và chủ động nhắn tin báo cho khách khi khách đã vào Team (`invite.joined`).

---

## 3. Lộ Trình Thực Hiện 4 Giai Đoạn (Trạng Thái: Đã Hoàn Tất 100%)

- [x] **Giai đoạn 1: Chuẩn hóa Endpoint Health Check & Tài liệu Đấu nối**
  - Xây dựng endpoint `GET /v1/health` và `GET /v1/healthz` trong `app/main.py` & `app/api/routes.py` với Pydantic schema `HealthCheckResponse` đầy đủ mô tả trong `app/schemas/api.py`.
- [x] **Giai đoạn 2: Di chuyển các hàm Service & Route Quản trị sang `app/`**
  - Tách hàm `_scan_and_cache_team`, `mask_email`, `get_cached_roster` vào module dùng chung `app/service/teams.py`.
  - Bổ sung toàn bộ các route quản trị (`/v1/sessions/*`, `/v1/teams/*`, `/v1/invites/*`) vào `app/api/routes.py` dưới lớp bảo vệ `require_hmac_auth`.
- [x] **Giai đoạn 3: Cập nhật Test Suite (`tests/`)**
  - Chuyển toàn bộ các bài test trong `tests/test_sheets_and_admin.py` sang gọi trực tiếp `/v1/*` trên `app.main:app` và sử dụng `app.service.teams`.
  - Đạt **129/129 bài kiểm thử PASS** mà không còn phụ thuộc vào `admin_ui`.
- [x] **Giai đoạn 4: Dọn dẹp UI & Bot khỏi Repo (`Cleanup`)**
  - Xóa các thư mục `admin_ui/`, `telegram_bot/`, và `design-system/`.
  - Cập nhật `docker-compose.yml` và `Dockerfile`: gỡ bỏ container/port `:8081`, chỉ giữ lại `canva-api` (`:8080`), `canva-worker`, và `itoken-server` (`:8787`).
  - Cập nhật `README.md` thành tài liệu chuẩn API Reference cho các repo vệ tinh.

---

## 4. Đặc Tả & Ví Dụ Đấu Nối Endpoint Health Check (`GET /v1/health` & `GET /v1/healthz`)

Đây là endpoint đầu tiên mà bất kỳ repo nào (WebUI, Telegram Bot, hệ thống giám sát Uptime/Docker) sẽ gọi để kiểm tra kết nối và khám phá trạng thái của `vhps-canva-service`.

### 4.1. Thông tin Request (Input)
- **Method:** `GET`
- **URL:** `http://<host>:8080/v1/health` (hoặc `http://<host>:8080/v1/healthz`)
- **Authentication:** **Không bắt buộc** (Public health probe để dễ dàng tích hợp với Docker healthcheck và trang trạng thái WebUI).
- **Query Parameters (Tùy chọn):**

| Tham số | Kiểu | Mặc định | Mô tả |
|---|---|---|---|
| `pool` | `string` | `"canva_default"` | Tên Pool muốn kiểm tra nhanh số lượng ghế trống (`stock.available_seats`). |
| `check_itoken` | `boolean` | `false` | Đặt `true` nếu muốn API thực hiện ping trực tiếp sang I-Token microservice (`CANVA_I_TOKEN_URL`) để kiểm tra trạng thái sống của sidecar. |

#### Ví dụ gọi bằng `cURL`:
```bash
# 1. Kiểm tra nhanh mặc định
curl -X GET "http://127.0.0.1:8080/v1/health"

# 2. Kiểm tra kèm theo pool cụ thể và ping thử I-Token sidecar
curl -X GET "http://127.0.0.1:8080/v1/health?pool=canva_default&check_itoken=true"
```

### 4.2. Thông tin Response (Output — HTTP `200 OK`)

```json
{
  "status": "ok",
  "service": "vhps-canva-service",
  "version": "1.0.0",
  "timestamp": "2026-10-30T09:35:00.123456Z",
  "api": "ok",
  "worker": "ok",
  "sheets": "ok",
  "accounts": "ok",
  "teams": "ok",
  "database": {
    "connected": true,
    "inventory_revision": 18,
    "accounts_total": 2,
    "accounts_healthy": 2,
    "teams_total": 2,
    "teams_sellable": 2,
    "active_invites_queued": 0,
    "active_invites_invited": 3,
    "outbox_latest_seq": 42,
    "outbox_acked_seq": 40
  },
  "stock": {
    "pool": "canva_default",
    "available_seats": 65,
    "inventory_revision": 18
  },
  "itoken_service": {
    "configured_url": "http://127.0.0.1:8787/mint-i",
    "status": "skipped"
  },
  "integration_guide": {
    "base_path": "/v1",
    "docs_url": "/docs",
    "openapi_url": "/openapi.json",
    "auth_methods": [
      "Header: X-API-Key: <CANVA_API_SECRET>",
      "Header: Authorization: Bearer <CANVA_API_SECRET>",
      "HMAC-SHA256: X-Timestamp, X-Nonce, X-Signature"
    ],
    "core_endpoints": {
      "health": "GET /v1/health",
      "stock": "GET /v1/stock?pool=canva_default",
      "list_teams": "GET /v1/teams?include_roster=true",
      "create_team": "POST /v1/teams",
      "scan_all_teams": "POST /v1/teams/scan-all",
      "scan_team": "POST /v1/teams/{team_id}/scan",
      "team_roster": "GET /v1/teams/{team_id}/roster",
      "team_ops_pause": "POST /v1/teams/{team_id}/ops-pause",
      "team_direct_invite": "POST /v1/teams/{team_id}/invite",
      "team_remove_member": "POST /v1/teams/{team_id}/members/remove",
      "team_delete_pending": "POST /v1/teams/{team_id}/pending/delete",
      "list_sessions": "GET /v1/sessions",
      "import_session": "POST /v1/sessions/import",
      "import_session_form": "POST /v1/sessions/import-form",
      "pause_account_teams": "POST /v1/sessions/{account_id}/pause-all-teams",
      "list_invites": "GET /v1/invites?reveal=true&limit=200",
      "create_invite": "POST /v1/invites",
      "get_invite": "GET /v1/invites/{order_code}",
      "reinvite": "POST /v1/invites/{order_code}/reinvite",
      "cancel_invite": "POST /v1/invites/{order_code}/cancel",
      "resolve_invite": "POST /v1/invites/{order_code}/resolve",
      "events_stream": "GET /v1/events?after=0&limit=100"
    }
  }
}
```
