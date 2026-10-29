# VHPS Canva Auto-Invite Service (`vhps-canva-service`)

Hệ thống tự động quản lý kho slot Canva Pro/Teams, điều phối gửi lời mời (invite), đối soát thành viên tham gia (reconcile) và cung cấp giao diện quản trị (Admin UI) cho **VietHa Premium Shop**.

Hệ thống được thiết kế theo kiến trúc **Plan v7 / v8 / v9.1**:
- **Đúc thuần Python 100% (`tools/castle_codec.py`):** Tự động đúc token chống bot **Castle.io (`"B"`, module `236954`)** và **Canva Fingerprint (`"F"`, module `421141`)** khớp bit-for-bit với Chrome 156, tích hợp cơ chế **Per-Account Hardware Persona** (`derive_account_persona`) và **Per-Request Behavioral Jitter** (`jitter_behavior_xv_ws`).
- **Tách rời Microservice lấy token `"I"` (`tools/i_token_server.py`):** Token reCAPTCHA Enterprise (`"I"`) không gắn với cookie tài khoản Canva nên một tiến trình/container `itoken-server` duy nhất (không cần đăng nhập tài khoản Canva) có thể cấp token `"I"` qua HTTP (`< 150 ms`) cho toàn bộ tài khoản và toàn bộ máy worker.
- **Worker & API siêu nhẹ (`curl_cffi`):** Các container API, Admin UI và Worker không cần cài trình duyệt hay giao diện đồ họa, chạy hoàn toàn bằng HTTP thuần (`curl_cffi` với Chrome TLS impersonation).

---

## 1. Kiến trúc Tổng quan & Cấu trúc Thư mục

```text
vhps-canva-service/
├── app/                        # Internal Bot <-> Service API (:8080, /v1, xác thực HMAC-SHA256)
│   ├── main.py                 # FastAPI app factory (:8080) & /v1/healthz
│   ├── api/                    # Routes (/v1/stock, /v1/invites, /v1/events, reinvite, cancel)
│   ├── db/                     # SQLite WAL schema, migrations, write_txn
│   ├── schemas/                # Pydantic contracts cho API & Outbox Events
│   ├── security/               # HMAC-SHA256 auth + Fernet mã hóa storage_state cookie
│   └── service/                # Logic giữ chỗ (stock/holds), admission, transactional outbox
├── admin_ui/                   # Admin Dashboard & Operational API (:8081/admin)
│   └── app.py                  # Quản lý Accounts, Teams, Orders, nhập Cookie, quét Roster trực tiếp
├── worker/                     # Tiến trình chạy ngầm xử lý hàng đợi Invite & Reconcile
│   ├── canva_client.py         # HttpCanvaClient (gọi invite_lib) & FakeCanvaClient (cho test)
│   ├── reconcile.py            # Máy trạng thái xử lý đơn, gửi invite, đối soát thành viên vào team
│   ├── webhook.py              # Đẩy sự kiện Outbox (HMAC-signed) về Bot
│   └── runner.py               # Vòng lặp chính của Worker
├── sheets/                     # Đồng bộ cấu hình Accounts/Teams & nạp Cookie từ Google Sheets
│   ├── cookie_parser.py        # Hỗ trợ Storage State JSON, Cookie-Editor JSON, Netscape, Raw header
│   └── sync.py                 # Poll & đồng bộ Google Sheets <-> SQLite
├── tools/                      # Bộ công cụ cốt lõi đúc Token & CLI Invite trực tiếp
│   ├── castle_codec.py         # Bộ giải mã & đúc thuần Python cho Castle ("B") và Fingerprint ("F")
│   ├── castle_chrome_profile.json # Golden Profile phần cứng Chrome 156
│   ├── i_token_server.py       # HTTP Microservice (:8787/mint-i) cấp token reCAPTCHA Enterprise ("I")
│   ├── invite_lib.py           # Thư viện gọi API Canva (create_headless, brand_info, members, pending, delete)
│   ├── pure_http_invite.py     # CLI gửi lời mời Canva trực tiếp bằng file cookie / Cookie header
│   ├── mint_b.py               # CLI đúc/giải mã token "B"
│   └── mint_f.py               # CLI đúc/giải mã token "F"
├── tests/                      # 125 bài kiểm thử tự động (Unit, Integration, Chaos, Codec)
├── Dockerfile                  # Multi-stage Dockerfile (`service` siêu nhẹ & `itoken` Chromium + Xvfb)
└── docker-compose.yml          # Khởi chạy trọn bộ 4 container: itoken-server, canva-api, canva-admin, canva-worker
```

---

## 2. Hướng dẫn Chạy bằng Docker (Khuyên dùng cho VPS Linux / Production)

`Dockerfile` được thiết kế gồm 2 target:
1. **`service` (Mặc định — ~150MB):** Chạy `canva-api` (`:8080`), `canva-admin` (`:8081`), và `canva-worker`. Hoàn toàn không chứa trình duyệt.
2. **`itoken`:** Chạy `tools/i_token_server.py` (`:8787`) bên trong màn hình ảo RAM **Xvfb** (`xvfb-run`) + Chromium (`--no-sandbox`), giúp vượt qua Cloudflare và Google BotGuard với điểm `0.9` trên mọi máy chủ Linux không có card màn hình.

### Bước 1: Tạo file `.env`
```bash
cp .env.example .env
```
Mở `.env` và điền các khóa bảo mật (tối thiểu `CANVA_API_SECRET`, `CANVA_EVENT_SECRET`, `CANVA_SECRET_KEY`).

### Bước 2: Khởi chạy toàn bộ hệ thống bằng Docker Compose
```bash
docker compose up -d --build
```
Sau khi khởi chạy:
- **I-Token Microservice:** `http://localhost:8787/health` (và `http://localhost:8787/mint-i`)
- **Internal Bot API:** `http://localhost:8080/v1/healthz`
- **Admin UI Dashboard:** Mở trình duyệt truy cập `http://localhost:8081/admin`

Xem log của các dịch vụ:
```bash
docker compose logs -f canva-worker
docker compose logs -f itoken-server
```

---

## 3. Hướng dẫn Cài đặt & Chạy Trực tiếp trên Máy (Windows / Linux / macOS)

### Bước 1: Cài đặt môi trường Python (>= 3.12)
Sử dụng `uv` (hoặc `pip` / `venv`):
```bash
uv sync
```
Hoặc với `venv`:
```powershell
python -m venv .venv
# Trên Windows:
.\.venv\Scripts\pip install -e .
# Trên Linux/macOS:
./.venv/bin/pip install -e .
```

### Bước 2: Sử dụng CLI mời trực tiếp 1 email (`tools/pure_http_invite.py`)
Bạn có thể mời nhanh bất kỳ email nào vào team Canva chỉ với file cookie (`storage_state.json`, Cookie-Editor JSON, hoặc chuỗi `Cookie:` header):

```powershell
# Cách A: Tự động lấy I-token ngầm trên máy hiện tại (tự nhận Chrome / Edge / Thorium / Brave)
.\.venv\Scripts\python.exe tools/pure_http_invite.py `
  --brand BAG6XrpQdbQ `
  --email customer@example.com `
  --role C `
  --cookies secrets/storage_state_acc2.json

# Cách B: Máy chạy CLI không cần trình duyệt, trỏ tới i_token_server.py qua --i-token-url (hoặc biến môi trường CANVA_I_TOKEN_URL)
.\.venv\Scripts\python.exe tools/pure_http_invite.py `
  --brand BAG6XrpQdbQ `
  --email customer@example.com `
  --role C `
  --cookies secrets/storage_state_acc2.json `
  --i-token-url http://127.0.0.1:8787/mint-i
```
> **Ghi chú Role:** `--role B` là **Team member** (Thành viên), `--role C` là **Team brand designer** (Nhà thiết kế thương hiệu).

Kết quả thành công trả về:
```json
{
  "status": 200,
  "accepted": true,
  "response": {
    "A?": "A",
    "A": [
      {
        "A?": "A",
        "N": "BAG6XrpQdbQ",
        "A": "customer@example.com",
        "B": "C",
        "F": "KT-STU_rKcAJ7WIpraYrJg"
      }
    ]
  }
}
```

### Bước 3: Chạy toàn bộ Hệ thống Dịch vụ (API + Admin UI + Worker) trên máy Local

1. **Khởi động I-Token Microservice (Terminal 1 — tùy chọn nếu muốn tách rời trình duyệt):**
   ```powershell
   .\.venv\Scripts\python.exe tools/i_token_server.py --host 127.0.0.1 --port 8787
   ```
2. **Khởi động Admin UI Dashboard trên cổng `8081` (Terminal 2):**
   ```powershell
   .\.venv\Scripts\uvicorn.exe admin_ui.app:app --host 0.0.0.0 --port 8081
   ```
   Truy cập `http://localhost:8081/admin` để:
   - Thêm tài khoản Canva, dán Cookie (`storage_state.json`, Cookie-Editor JSON, hoặc chuỗi `CAZ=...; __cuid=...; CAU=...`).
   - Thêm Team (`brand_id` dạng `BAG...`), bấm **Scan** để tự động quét sĩ số tối đa (`max_capacity`), danh sách thành viên hiện tại (`members`) và lời mời đang chờ (`pending`).
   - Tạo đơn mời thử nghiệm hoặc xử lý các đơn cần kiểm tra.
3. **Khởi động Internal Bot API trên cổng `8080` (Terminal 3):**
   ```powershell
   .\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8080
   ```
4. **Khởi động Background Worker (Terminal 4):**
   ```powershell
   .\.venv\Scripts\python.exe -m worker.runner
   ```

---

## 4. Kiểm thử Tự động (Test Suite)

Chạy toàn bộ 125 bài kiểm thử (bao gồm kiểm thử bit-exact roundtrip cho Castle `"B"` & Fingerprint `"F"`, HMAC Auth, Admission, Stock/Hold, Admin UI, và Worker Reconcile):

```powershell
.\.venv\Scripts\pytest.exe
```
