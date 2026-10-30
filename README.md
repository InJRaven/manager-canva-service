# VHPS Canva Auto-Invite Service (`vhps-canva-service`)

Dịch vụ **Pure Headless Core REST API & Worker Service** quản lý kho ghế (Stock Reservation), điều phối gửi lời mời tự động (Auto-Invite), quét đồng bộ thành viên (Team Roster Sync) và phát luồng sự kiện thời gian thực (Transactional Outbox Event Stream) cho **VietHa Premium Shop**.

Repo này đóng vai trò là **Core Backend Service độc lập** (chạy tại cổng `:8080`, tiền tố `/v1`). Các hệ thống vệ tinh như **Admin WebUI**, **Telegram Bot** và **Backend Web Bán Hàng** giao tiếp hoàn toàn qua HTTP REST API chuẩn OpenAPI.

---

## 1. Điểm Nổi Bật Kiến Trúc (Plan v7 / v8 / v9.1)

- **100% Pure Headless REST API (`:8080/v1/*`):** Gộp toàn bộ nghiệp vụ của Shop Backend, Admin WebUI và Telegram Bot vào một cổng API duy nhất có tài liệu Swagger tương tác tại `/docs` và `/openapi.json`.
- **Đúc Token Chống Bot Thuần Python (`tools/castle_codec.py`):** Tự động đúc token **Castle.io (`"B"`, module `236954`)** và **Canva Fingerprint (`"F"`, module `421141`)** khớp bit-for-bit với Chrome 156, tích hợp **Per-Account Hardware Persona** (`derive_account_persona`) và **Per-Request Behavioral Jitter** (`jitter_behavior_xv_ws`).
- **Tách Rời Microservice Cấp Token `"I"` (`tools/i_token_server.py`):** Token reCAPTCHA Enterprise (`"I"`) không gắn với cookie tài khoản Canva. Một container/tiến trình `itoken-server` (`:8787`) duy nhất (chạy Chromium + Xvfb trong RAM trên trang `/login` không cần đăng nhập) có thể cấp token `"I"` qua HTTP (`< 150 ms`, score `0.9`) cho toàn bộ tài khoản và toàn bộ worker.
- **API & Worker Siêu Nhẹ (`curl_cffi`):** Các container `canva-api` và `canva-worker` không cần cài trình duyệt (~150MB), thực hiện toàn bộ quy trình `assess` $\rightarrow$ `create` và quản lý thành viên bằng HTTP thuần (`curl_cffi` với Chrome TLS impersonation).
- **Bảo Mật Cookie Tuyệt Đối (`app/security/session_crypto.py`):** Cookie Canva (`storage_state`) được mã hóa Fernet trong SQLite WAL DB và **không bao giờ** xuất hiện trong bất kỳ phản hồi API hay thông báo lỗi nào.

---

## 2. Sơ Đồ Kiến Trúc & Cấu Trúc Thư Mục

```text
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

### Cấu trúc thư mục
```text
vhps-canva-service/
├── app/                        # Headless Core & Management REST API (:8080, /v1)
│   ├── main.py                 # FastAPI app factory (:8080), /v1/health, /v1/healthz, /docs
│   ├── config.py               # Nạp cấu hình môi trường (.env)
│   ├── api/
│   │   ├── auth.py             # Middleware xác thực X-API-Key / Bearer / HMAC-SHA256
│   │   └── routes.py           # Toàn bộ 22 endpoint nghiệp vụ & quản trị dưới /v1/*
│   ├── db/                     # SQLite WAL connection, migrations, write_txn
│   ├── schemas/                # Pydantic request/response contracts & Outbox Event types
│   ├── security/               # HMAC-SHA256 verification + Fernet cookie encryption
│   └── service/                # Stock/hold math, order admission, team scanner, outbox
├── worker/                     # Tiến trình chạy ngầm xử lý hàng đợi Invite & Reconcile
│   ├── canva_client.py         # HttpCanvaClient (gọi invite_lib) & FakeCanvaClient (cho test)
│   ├── reconcile.py            # Máy trạng thái gửi invite, đối soát join, thu hồi TTL 30p
│   ├── webhook.py              # Đẩy sự kiện Outbox (HMAC-signed) về hệ thống ngoài
│   └── runner.py               # Vòng lặp chính của Background Worker
├── sheets/                     # Đồng bộ cấu hình Accounts/Teams & nạp Cookie từ Google Sheets
│   ├── cookie_parser.py        # Hỗ trợ Storage State JSON, Cookie-Editor JSON, Netscape, Raw header
│   └── sync.py                 # Poll & đồng bộ Google Sheets <-> SQLite
├── tools/                      # Bộ công cụ cốt lõi đúc Token & CLI Invite trực tiếp
│   ├── castle_codec.py         # Bộ giải mã & đúc thuần Python cho Castle ("B") và Fingerprint ("F")
│   ├── castle_chrome_profile.json # Golden Profile phần cứng Chrome 156
│   ├── i_token_server.py       # HTTP Microservice (:8787/mint-i) cấp token reCAPTCHA Enterprise ("I")
│   ├── invite_lib.py           # Thư viện gọi API Canva (create_headless, brand_info, members, pending, delete, remove_member)
│   ├── pure_http_invite.py     # CLI gửi lời mời Canva trực tiếp bằng file cookie / Cookie header
│   ├── mint_b.py               # CLI đúc/giải mã token "B"
│   └── mint_f.py               # CLI đúc/giải mã token "F"
├── tests/                      # 129 bài kiểm thử tự động (Unit, Integration, Chaos, Codec, Headless API)
├── Dockerfile                  # Multi-stage Dockerfile (`service` siêu nhẹ & `itoken` Chromium + Xvfb)
├── docker-compose.yml          # Khởi chạy trọn bộ 3 container: itoken-server, canva-api, canva-worker
└── HEADLESS_API_MIGRATION_PLAN.md # Tài liệu đặc tả kiến trúc Headless API
```

---

## 3. Xác Thực & Danh Mục REST API (`/v1/*` trên cổng `:8080`)

Tài liệu OpenAPI / Swagger UI đầy đủ luôn sẵn sàng tại:
- **Swagger UI:** `http://localhost:8080/docs`
- **OpenAPI JSON:** `http://localhost:8080/openapi.json`

### 3.1. Cơ chế Xác thực (Authentication)
Mọi endpoint dưới `/v1/*` (trừ `GET /v1/health` và `GET /v1/healthz`) đều yêu cầu xác thực bằng khóa bí mật `CANVA_API_SECRET` thông qua **1 trong 3 cách**:
1. **Header `X-API-Key` (Khuyên dùng cho WebUI / Telegram Bot):**
   ```http
   X-API-Key: <CANVA_API_SECRET>
   ```
2. **Header `Authorization: Bearer`:**
   ```http
   Authorization: Bearer <CANVA_API_SECRET>
   ```
3. **Chữ ký `HMAC-SHA256` (Chống replay với Nonce + Timestamp):**
   ```http
   X-Timestamp: <unix_epoch_seconds>
   X-Nonce: <unique_random_string>
   X-Signature: <hex_hmac_sha256>
   ```

### 3.2. Nhóm A — Health & Discovery (Public, không cần Auth)
| Method & Path | Mô tả |
|---|---|
| `GET /v1/health` | Kiểm tra sức khỏe toàn diện: kết nối SQLite, số lượng Account/Team khả dụng, số ghế trống (`stock.available_seats`), hàng đợi `invites`, sequence `outbox`, trạng thái `itoken_service` (thêm `?check_itoken=true` để ping trực tiếp `:8787`) và chỉ dẫn `integration_guide`. |
| `GET /v1/healthz` | Alias tương thích chuẩn liveness probe của Docker / Kubernetes. |

### 3.3. Nhóm B — Quản Lý Tài Khoản Cookie Canva (`/v1/sessions`)
| Method & Path | Mô tả |
|---|---|
| `GET /v1/sessions` | Liệt kê tất cả tài khoản Canva đã nạp (`id`, `label`, `owner_email`, `session_status`, `health`, `cookie_hash`). Không bao giờ lộ `storage_state`. |
| `POST /v1/sessions/import` | Nạp Cookie Canva (JSON body: `raw_cookie`, tùy chọn `label`, `external_team_id`, `pool="canva_default"`, `auto_scan=true`). Tự động bóc tách Brand ID từ cookie `CB` / `CAU`, tạo Team và quét trực tiếp sĩ số + danh sách thành viên từ Canva. |
| `POST /v1/sessions/import-form` | Nạp Cookie Canva qua `multipart/form-data` hoặc `application/x-www-form-urlencoded` (tiện lợi khi dán chuỗi cookie thô có chứa dấu ngoặc kép `"`). |
| `POST /v1/sessions/{account_id}/pause-all-teams` | Tạm dừng khẩn cấp (`ops_paused=1`) toàn bộ Team thuộc tài khoản chỉ định. |

### 3.4. Nhóm C — Quản Lý Team & Thành Viên (`/v1/teams`)
| Method & Path | Mô tả |
|---|---|
| `GET /v1/teams` | Danh sách các Team Canva. Hỗ trợ query `?pool=canva_default&include_inactive=true&include_roster=true`. |
| `POST /v1/teams` | Tạo mới hoặc cập nhật Team Canva (`account_id`, `external_team_id`, `team_name`, `pool`, `capacity_detected`). |
| `POST /v1/teams/scan-all` | Quét đồng bộ trực tiếp toàn bộ Team từ Canva (`capacity_detected`, `members_count`, `pending_count`, `free_seats`). |
| `POST /v1/teams/{team_id}/scan` | Quét đồng bộ trực tiếp 1 Team chỉ định từ Canva và trả về `roster` mới nhất. |
| `GET /v1/teams/{team_id}/roster` | Xem danh sách chi tiết `members` (`email`, `user_id`, `display_name`, `role`, `joined_at`, `order_code`, `subscription_days`, `membership_expires_at`) và `pending` invitations. (Alias: `GET /v1/teams/{team_id}/members`). |
| `POST /v1/teams/{team_id}/ops-pause` | Bật/tắt tạm dừng vận hành Team (`{"ops_paused": true/false, "reason": "..."}`). Cập nhật tức thì số ghế trống của Pool. |
| `POST /v1/teams/{team_id}/invite` | Mời trực tiếp 1 email vào đúng `team_id` chỉ định (`{"email": "...", "role": "B"|"C", "subscription_days": 30}`), chạy gửi lời mời ngay và trả về trạng thái `accepted`, `pending_count`, `pending`. |
| `POST /v1/teams/{team_id}/pending/delete` | Thu hồi lời mời đang chờ (`pending`) của một email (`{"email": "..."}`) trực tiếp trên Canva, đồng thời hủy đơn đang chờ và giải phóng ghế giữ. |
| `POST /v1/teams/{team_id}/members/remove` | Xóa thành viên đã vào Team (`{"email": "..."}` hoặc `{"user_id": "U..."}`) khỏi Canva, xóa khỏi bảng `team_members`, hủy đơn `joined` tương ứng và giải phóng ghế. |
| `POST /v1/teams/{team_id}/members/expiration` | Đặt hạn mới (`subscription_days`), gia hạn cộng dồn (`extend_days`), đặt mốc thời gian cụ thể (`expires_at`), hoặc chuyển thành vĩnh viễn (`unlimited: true`) cho một thành viên trong Team. |
| `GET /v1/members/expiring` | Liệt kê tất cả thành viên có thời hạn (`?within_days=7` hoặc `?expired_only=true&team_id=...`), sắp xếp theo hạn gần nhất kèm `days_remaining` và `is_expired`. |
| `POST /v1/members/expire-sweep` | Quét và tự động kick ngay lập tức mọi thành viên đã hết hạn (`membership_expires_at <= now`) khỏi Canva Team (cũng chạy tự động ở mỗi chu kỳ `worker.runner`). |

### 3.5. Nhóm D — Kho Ghế & Đơn Hàng Lời Mời (`/v1/stock`, `/v1/invites`)
| Method & Path | Mô tả |
|---|---|
| `GET /v1/stock?pool=canva_default` | Trả về số ghế trống khả dụng (`available`), thời điểm đọc (`as_of`) và `inventory_revision`. |
| `POST /v1/invites` | Tạo đơn mời mới kèm header `Idempotency-Key`. Hỗ trợ truyền `"subscription_days": 30` (hoặc số ngày bất kỳ: `7`, `30`, `90`, `365`; chỉ bắt đầu tính giờ đếm ngược từ thời điểm khách thực sự bấm chấp nhận vào Team `joined_at`). Nếu truyền `"run_immediately": true`, hệ thống gửi lời mời Canva ngay trong request. |
| `GET /v1/invites` | Danh sách đơn mời (lọc theo `status`, `pool`, `q`, `limit`, `reveal=true` để hiển thị email đầy đủ thay vì `email_masked`). |
| `GET /v1/invites/{order_code}` | Chi tiết trạng thái đơn hàng (`subscription_days`, `joined_at`, `membership_expires_at`), thông tin giữ ghế (`reservation`) và lịch sử các lần gửi (`history`). |
| `POST /v1/invites/{order_code}/reinvite` | Yêu cầu gửi lại lời mời cho đơn hàng đã hết hạn (`expired`), tự động kế thừa `subscription_days` của đơn. |
| `POST /v1/invites/{order_code}/extend` | Gia hạn thêm ngày (`{"extend_days": 30}`), đặt lại số ngày gói (`{"subscription_days": 60}`) hoặc mở vĩnh viễn (`{"unlimited": true}`) theo mã đơn hàng `order_code`. |
| `POST /v1/invites/{order_code}/cancel` | Hủy đơn hàng (`{"reason": "...", "pool": "canva_default"}`) và giải phóng ghế giữ. |
| `POST /v1/invites/{order_code}/resolve` | Admin xác nhận thủ công kết quả đơn (`{"resolution": "joined" | "not_joined_expired", "note": "..."}`). |

### 3.6. Nhóm E — Luồng Sự Kiện Outbox (`/v1/events`)
| Method & Path | Mô tả |
|---|---|
| `GET /v1/events?after=0&limit=100` | Đọc luồng sự kiện Outbox theo thứ tự tăng dần `seq` (`invite.accepted`, `invite.sent`, `invite.joined`, `invite.expired`, `invite.failed`, `invite.cancelled`, `membership.closed`, `inventory.changed`). Hỗ trợ gửi kèm header `X-Canva-Ack-Seq: <seq>` để xác nhận mốc đã xử lý. |

---

## 4. Hướng Dẫn Triển Khai Bằng Docker (Khuyên Dùng Cho VPS / Production)

`Dockerfile` gồm 2 target tối ưu:
1. **`service` (Mặc định — ~150MB):** Chạy `canva-api` (`:8080`) và `canva-worker` (100% không chứa trình duyệt).
2. **`itoken`:** Chạy `tools/i_token_server.py` (`:8787`) bên trong màn hình ảo RAM **Xvfb** + Chromium trên trang `https://www.canva.com/login`.

### Bước 1: Tạo file cấu hình `.env`
```bash
cp .env.example .env
```
Cấu hình các biến quan trọng trong `.env`:
- `CANVA_API_SECRET`: Khóa bảo mật cho header `X-API-Key` / `Bearer` / `HMAC`.
- `CANVA_EVENT_SECRET`: Khóa ký webhook Outbox.
- `CANVA_SECRET_KEY`: Khóa mã hóa Fernet cho cookie `storage_state` trong DB.

### Bước 2: Khởi chạy với Docker Compose
```bash
docker compose up -d --build
```
Kiểm tra nhanh sau khi khởi chạy:
- **Health Check Core API:** `curl http://localhost:8080/v1/health?check_itoken=true`
- **Swagger UI:** `http://localhost:8080/docs`
- **Health Check I-Token Sidecar:** `curl http://localhost:8787/health`

---

## 5. Hướng Dẫn Chạy Trực Tiếp Trên Máy Local (Windows / Linux / macOS)

### Bước 1: Cài đặt môi trường Python (>= 3.12)
```bash
uv sync
```
Hoặc sử dụng `venv`:
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e .
```

### Bước 2: Khởi chạy các dịch vụ
1. **Khởi động I-Token Microservice (Terminal 1 — tùy chọn, hoặc để API/Worker tự gọi CDP ngầm):**
   ```powershell
   .\.venv\Scripts\python.exe tools/i_token_server.py --host 127.0.0.1 --port 8787
   ```
2. **Khởi động Headless REST API trên cổng `8080` (Terminal 2):**
   ```powershell
   .\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8080
   ```
3. **Khởi động Background Worker (Terminal 3):**
   ```powershell
   .\.venv\Scripts\python.exe -m worker.runner
   ```

### Bước 3: Sử dụng CLI mời trực tiếp 1 email (`tools/pure_http_invite.py`)
```powershell
.\.venv\Scripts\python.exe tools/pure_http_invite.py `
  --brand BAG6XrpQdbQ `
  --email customer@example.com `
  --role C `
  --cookies secrets/storage_state_acc2.json
```
> **Ghi chú Role:** `--role B` là **Team member** (Thành viên), `--role C` là **Team brand designer** (Nhà thiết kế thương hiệu).

---

## 6. Kiểm Thử Tự Động (Automated Test Suite)

Chạy toàn bộ **132 bài kiểm thử** (Unit, Integration, Castle `"B"` & Fingerprint `"F"` bit-exact roundtrip, Cookie Parser, Session Crypto, Headless API `/v1/*`, Timed Membership & Auto-Kick, và Worker Reconcile):

```powershell
.\.venv\Scripts\pytest.exe -v
```
