# PLAN v7: Tự động mời slot Canva - Canva Service độc lập, crash-safe, inventory-safe

> **Mục tiêu của v7:** giữ nguyên kiến trúc tách service của v3, nhưng sửa các điểm có thể gây lỗi production: giữ slot ngay sau khi khách đã trả tiền, không đếm trùng ghế thật với reservation nội bộ, recovery khi Chromium chết giữa thao tác Invite/Revoke, event cursor không mất sự kiện, Telegram notification có outbox riêng, nhận diện Team/Workspace không phụ thuộc `owner_email`, và tích hợp đúng với repo hiện tại.
>
> **Đã chốt:** (1) hết 30 phút chưa vào -> khách chọn **Mời lại** (tối đa 2 lần trong 24h kể từ lần mời đầu, được đổi email) hoặc **Hoàn tiền**; (2) mỗi đơn = **1 slot**; (3) service **chỉ dùng cookie/session**, không lưu mật khẩu, TOTP/2FA secret, OTP mailbox credential và không tự đăng nhập; (4) Canva Service là **repo/container/DB riêng**; (5) chạy cùng VPS nhưng nối bằng Docker network riêng; (6) không có bot Telegram thứ hai; (7) Google Sheets là cổng nhập/xem/sao lưu cookie, DB service là nguồn sự thật; (8) `SHEETS_COOKIE_MODE=keep` vẫn là quyết định hiện tại; (9) email khách và email account **vẫn được lưu khi nghiệp vụ cần**, nhưng credential đăng nhập nhạy cảm ngoài cookie thì không lưu.
>
> **Nguyên tắc v7:** tiền thuộc Bot, lời mời và Team/ghế vật lý thuộc Canva Service, còn **quyền bán một slot** phải được bảo toàn xuyên suốt từ lúc khách thanh toán tới lúc lời mời kết thúc. Không có bước nào được tạo tình huống 2 khách đã trả tiền tranh 1 ghế.
>
> **Review status:** Opus vòng 3 xác nhận v6 đã xử lý đúng toàn bộ N1-N5 và L6-L11, đồng thời đồng ý thiết kế `order_reservations`. v7 áp dụng 4 điều kiện cuối R1-R4: cancel tombstone đóng race refund-vs-delayed-submit, sửa semantics Service hold, kiểm giới hạn round trước browser side-effect, và deadline rõ cho mọi hold reason. L12-L14 cũng được đưa vào checklist/test. Sau các sửa này, không còn Blocker/High/Medium nào đang mở theo review vòng 3.
>
> **Canva API gate mới:** Canva hiện có **Admin API chính thức** để quản lý Team/invitation nhưng chỉ dành cho Canva Enterprise, District và Campus ở cấp Organization Admin. P0 phải kiểm tra eligibility trước khi đầu tư browser automation. Nếu account mục tiêu đủ điều kiện, ưu tiên Admin API và review lại kiến trúc; nếu là Canva Business/không đủ điều kiện thì tiếp tục nhánh cookie + Playwright của plan này.
>
> Tài liệu này chỉ là kế hoạch. Repo `VietHa-PremiumShop` chưa bị sửa. Các tham chiếu dòng bên dưới khớp snapshot repo đã review ngày 06/10/2026 và có thể lệch sau khi repo thay đổi.

---

## 1. Mục tiêu & phạm vi

1. Khách mua sản phẩm "Slot Canva" bằng ví / bank / USDT như hiện tại.
2. Ngay khi đơn **paid**, Bot giữ một reservation logic cho đơn đó rồi hỏi email Canva.
3. Khách xác nhận email -> Bot gửi yêu cầu bất đồng bộ sang Canva Service.
4. Canva Service chọn đúng Team còn ghế, dùng cookie/session đã import để mời email.
5. Service tự phát hiện kết quả:
   - Khách vào đúng Team -> `joined`, Bot báo thành công, đơn `delivered`.
   - Quá 30 phút chưa vào -> Service thu hồi lời mời, xác minh Pending đã biến mất, Bot hiện **Mời lại / Hoàn tiền**.
6. Nếu browser/service/bot restart ở bất kỳ điểm nào, trạng thái được reconcile từ DB + trạng thái thật trên Canva, không mời đôi, không hoàn đôi, không mất đơn.
7. Admin quản lý account/session, Team, ghế, lời mời và Sheets ngay cả khi bot Telegram tắt.

### Ngoài phạm vi v1

- Tự mua hoặc gia hạn Canva.
- Tự nhập mật khẩu, Google login, OTP, 2FA, TOTP.
- Qty > 1 cho một order.
- Tự động hoá xử lý thanh toán hoàn về bank/USDT. Hoàn tiền tự động chỉ về ví Bot.
- Hỗ trợ nhiều loại role phức tạp. v1 chỉ mời role Member tiêu chuẩn.

---

## 2. Hiện trạng repo & điểm móc đã kiểm chứng

| Thành phần | Vị trí snapshot | Vai trò trong v7 |
|---|---:|---|
| `deliver_product()` | `shop_bot_v2_start_show_products_final.py:4546` | **Điểm rẽ Canva phải đặt tại đây, trước `_autobuy_refill()`** |
| `_autobuy_refill()` | `:4575` | Canva không được đi vào logic dropship/key |
| `_deliver_product_once()` | `:4704` | Giữ nguyên cho sản phẩm key thường |
| `_autobuy_refund()` | `:4648` | Mẫu transaction hoàn tiền idempotent, không gọi trực tiếp cho Canva |
| `get_link_stock()` | `:2613` | Mẫu cache ảnh chụp nguồn ngoài, stale -> 0 |
| `get_available_stock()` | `:2631` | Thêm nhánh Canva riêng, có reservation local |
| `handle_message()` | `:8166` | Nhận email khách theo state bền trong DB |
| `_read_signed_internal_body()` | `:8756` | **Chỉ lấy ý tưởng HMAC. Không tái dùng nguyên helper vì helper MB chỉ cho loopback** |
| `mbbank_watcher_supervisor()` | `:9083` | Mẫu supervisor tiến trình ngoài |
| `notify_admins()` | `:5123` | Bot phát cảnh báo admin sau khi event được nhập vào outbox notify |
| `orders.bot_profile` | repo hiện có | Chọn đúng bot/profile khi gửi khách |
| `secret_encrypt/decrypt` | repo hiện có | Chỉ làm mẫu, service dùng key riêng |

### 2.1 Điều chỉnh quan trọng so với v3

`deliver_product()` hiện chạy `_autobuy_refill()` **trước** `_deliver_product_once()`. Vì vậy nhánh Canva không được đặt chỉ trong `_deliver_product_once()`.

Luồng mục tiêu:

```python
async def deliver_product(...):
    lock = _delivery_locks.setdefault(order_code, asyncio.Lock())
    async with lock:
        if product.delivery_type == "canva_invite":
            return await _start_canva_delivery(...)

        await _autobuy_refill(...)
        return await _deliver_product_once(...)
```

`_start_canva_delivery()` phải idempotent: retry đơn `processing` chỉ đọc lại `canva_orders` hiện tại, không tạo reservation mới, không reset deadline và không hỏi email lần hai.

### 2.2 HMAC webhook Canva phải có helper riêng

`_read_signed_internal_body()` hiện kiểm source IP chỉ là `127.0.0.1` / `::1`. Container `canva-service` sẽ xuất hiện bằng IP Docker nên nếu tái dùng nguyên helper, webhook Canva sẽ bị `403 loopback_only`.

Tạo helper riêng, ví dụ `_read_signed_canva_body()`:

- HMAC SHA-256.
- timestamp skew.
- nonce chống replay.
- body hash.
- max body size.
- không yêu cầu loopback.
- route chỉ nghe trên cổng nội bộ của Bot và chỉ nằm trên `canva-net`.

---

## 3. Kiến trúc

```text
                                         Docker canva-net
┌──────────┐       ┌────────────────────────────────┐          ┌──────────────────────────────────┐
│ Khách    │◀─────▶│ vhps-bot                       │ REST     │ canva-service                    │
│ Telegram │       │                                │ HMAC ───▶│                                  │
└──────────┘       │ • order / payment / wallet     │          │ • Internal API :8080             │
                   │ • local paid reservations      │◀─────────│ • scheduler + reconcile          │
                   │ • ask/confirm email            │ webhook  │ • event outbox                   │
                   │ • canva_orders mirror          │ + pull   │ • SQLite WAL                     │
                   │ • notification outbox          │          │ • Sheets sync                    │
                   │ • stock cache                  │          │                                  │
                   └────────────────────────────────┘          │ supervisor                       │
                                                               │      │                           │
                                                               │      ▼                           │
                                                               │ browser-worker                  │
                                                               │ 1 Chromium + contexts/locks     │
                                                               └──────┬───────────────────────────┘
                                                                      ▼
                                                                   canva.com

                                      Caddy / TLS
                                           │
                                           ▼
                                  Admin UI :8081
                                  chỉ network proxy
```

### 3.1 Ranh giới trách nhiệm

| Dữ liệu / hành vi | Canva Service | Bot |
|---|---|---|
| Cookie/session Canva | ✅ mã hoá trong DB service; có bản plaintext trên Sheets vì đã chốt `keep` | ❌ không thấy |
| Account đăng nhập / Team / Workspace | ✅ | chỉ đọc label/pool khi cần |
| Members / Pending vật lý | ✅ | ❌ |
| Ghế vật lý và assignment Team | ✅ | cache tổng theo pool |
| Reservation của **đơn paid chưa submit** | ❌ | ✅ |
| Lifecycle lời mời sau khi service nhận order | ✅ | mirror |
| Tiền, order, wallet, refund | ❌ | ✅ nguồn sự thật |
| Email khách | nhận để thao tác | ✅ nguồn giao tiếp, mirror state |
| Telegram notification | chỉ phát event | ✅ |
| Admin UI Canva | ✅ | dashboard chỉ hiển thị health/stock/link |

### 3.2 Invariant bắt buộc

Các invariant dưới đây là tiêu chí correctness, không phải tối ưu:

1. **Tiền và reservation chuyển trạng thái nguyên tử ở Bot.** Không tồn tại khe mà order đã `paid` nhưng vừa không còn nằm trong `pending_payment` vừa chưa có local Canva reservation.
2. **Không bán quá entitlement do race nội bộ.** Mọi pending-order creation và wallet purchase phải re-check tồn kho trong `BEGIN IMMEDIATE` trước khi commit reservation.
3. **Một slot đã bán luôn được giữ đúng một lần hoặc bảo thủ hơn một lần.** Trước Service accept, Bot giữ local reservation; từ lần Service accept đầu tiên, Service tạo **`order_reservation` bền theo `order_code`** và giữ entitlement đó liên tục tới `joined` hoặc explicit `cancelled` cho refund. Chấp nhận under-sell tạm thời; không chấp nhận đếm slot bằng 0 lần trong bất kỳ handoff/event gap nào.
4. **Snapshot Service cũ không được tạo khe oversell sau `accepted`.** Bot giữ shadow reservation cho order accepted cho tới khi có `/stock` snapshot mang **`inventory_revision >= accepted_revision`** của order đó. Timestamp `as_of` chỉ dùng freshness/audit, không dùng một mình cho correctness.
5. **Physical Pending không bị trừ hai lần.** Một invite đã hiện trong Canva Pending thì không còn được tính như synthetic hold.
6. **Order mới không được giao miễn phí vì email đã là Member.** Nếu email đã là member trước intent Invite của order hiện tại, trả `already_member`, không đánh `joined`.
7. **Browser side-effect không blind retry.** `inviting/revoking` luôn có lease + reconcile. Trước Invite có write-ahead `click_intent_at` sau khi fresh-scan xác nhận email chưa ở Members/Pending.
8. **Refund không đi trước trạng thái ghế.** Có khả năng Service đã nhận order thì `expired` **chưa** giải phóng entitlement; Bot phải gọi cancel và chỉ refund sau Service xác nhận `cancelled` an toàn. `joined` tuyệt đối không auto-refund.
9. **Expired/failed/review-pending vẫn giữ entitlement nếu khách còn quyền xử lý.** Nếu Service chưa từng accept, Bot giữ local reservation. Nếu Service đã accept, `order_reservation` của Service tiếp tục giữ pool capacity; event chỉ đồng bộ UX/state, **không được là cơ chế chuyển quyền giữ slot ngược về Bot**.
10. **Committed Service entitlement có ưu tiên hơn đơn mới.** `/stock` và admission phải trừ mọi `order_reservation` đang `held` nhưng chưa được physical Member/Pending đại diện, gồm `waiting_capacity`, chờ email mới, expired-choice và review. Scheduler ưu tiên reservation cũ khi cần Team assignment.
11. **Một order đã từng bắt đầu gửi sang Service không bao giờ được refund chỉ vì `GET` chưa thấy order.** `first_submit_at` được commit trước network call đầu tiên; từ thời điểm đó mọi refund phải đi qua `/cancel`. `/cancel` trên order Service chưa nhận tạo **released tombstone** để mọi POST `/invites` đến trễ bị `409 order_closed`.
12. **Mọi entitlement hold phải có owner + deadline/resolve rule.** Không có `awaiting_email`, `waiting_capacity`, `expired_choice` hay max-attempt state nào được giữ slot vô thời hạn. Suspicious `review_pending` là ngoại lệ duy nhất không auto-refund, nhưng có SLA nhắc/admin resolution rõ ràng.
13. **Event cursor chỉ tăng theo pull contiguous.** Webhook không thay đổi `last_pull_seq`.
14. **Notification intent exactly-once trong DB; Telegram delivery at-least-once.** Không tuyên bố exactly-once đối với API Telegram.
15. **Chỉ tiến trình Bot `primary` chạy Canva background loops + webhook route.** `secondary` chỉ ghi/read DB và nhận input khách; primary gửi notification bằng đúng `bot_profile`.
16. **Không fallback âm thầm pool.** Sản phẩm `delivery_type='canva_invite'` bắt buộc có `canva_pool` hợp lệ.

Các thay đổi Canva do con người trực tiếp trên Canva có thể làm giảm capacity sau khi khách đã trả tiền. Hệ thống không thể ngăn external capacity shrink; trường hợp đó chuyển `waiting_capacity`, ưu tiên backlog cũ và refund theo SLA thay vì mời vượt ghế.

### 3.3 Mô hình concurrency browser

v1 mặc định:

- một browser-worker process;
- một Chromium;
- nhiều BrowserContext theo session/account khi cần;
- **per-account lock** để một account không bị thao tác song song;
- global browser concurrency mặc định `1`, chỉ tăng sau P0/load test.

Worker dùng **priority queue**:

1. Revoke đã đến hạn / cancel đang chờ.
2. Invite order đã paid.
3. Reconcile `invited/revoking/vanished` đang có tiền liên quan.
4. Team có accepted backlog / `waiting_capacity`.
5. Refresh inventory Team rảnh theo target 30-60 phút.
6. Health-check session nền.

Không yêu cầu mọi Team phải fresh trong 5 phút. Tách hai khái niệm:

```text
CANVA_TEAM_REFRESH_TARGET_SECONDS = 1800   # mục tiêu quét nền, mặc định 30m
CANVA_TEAM_STOCK_HARD_STALE_SECONDS = 21600 # hard stale 6h, P0 có thể giảm
```

- Trước **mỗi Invite/Revoke** luôn fresh-scan Team bất kể snapshot bao nhiêu tuổi.
- Snapshot quá hard-stale thì Team không đóng góp `/stock` cho tới khi sync lại.
- P0 phải đo `People scan latency` và tính **team budget** cho concurrency 1. Nếu SLA không đạt, tăng concurrency có kiểm soát hoặc chia worker; không đoán bằng số Team cố định.

### 3.4 Canva Admin API eligibility gate

Trước khi chốt browser-worker, P0 kiểm tra từng loại account mục tiêu có **Organization Admin + Admin API** hay không.

- Nếu đủ điều kiện Canva Enterprise / District / Campus: ưu tiên API chính thức để list Team, list invitation, create/cancel invitation, membership lookup. Khi đó cookie/browser chỉ còn fallback hoặc bỏ hẳn.
- Nếu Canva Business hoặc account không có organization-level Admin API: tiếp tục nhánh Playwright của v7.
- Không xây song song hai backend ở v1 khi chưa có nhu cầu. Đây là **go/no-go gate**, không phải yêu cầu over-engineer adapter ngay từ đầu.

## 4. Hợp đồng API

### 4.1 Hai cổng tách biệt

- Internal API: `http://canva-service:8080/v1`, **không publish ra host và không route qua Caddy**.
- Admin UI: `http://canva-service:8081`, route qua Caddy TLS.

Tách cổng giảm nguy cơ public nhầm `/v1`. Nếu cùng một container tham gia cả `canva-net` và `proxy`, port 8080 vẫn có thể được các container cùng network nhìn thấy; vì vậy production nên thêm firewall/network policy hoặc tách Admin UI thành sidecar/container riêng nếu muốn isolation mạng cứng. HMAC vẫn là lớp xác thực bắt buộc.

### 4.2 Xác thực Bot -> Service và Service -> Bot

Hai secret độc lập:

- `CANVA_API_SECRET`: Bot -> Service.
- `CANVA_EVENT_SECRET`: Service -> Bot.

Header:

```text
X-Timestamp: unix seconds
X-Nonce: random unique
X-Signature: HMAC_SHA256(secret,
  "{ts}.{nonce}.{method}.{canonical_target}.{sha256(body)}")
```

`canonical_target` **bao gồm query string**. Canonicalization dùng một hàm chung ở hai repo:

```text
/path?key1=value1&key2=value2
```

- sort query theo `(key, value)`;
- percent-encode theo cùng một rule RFC3986;
- request không query thì chỉ là path;
- contract test phải có query reordered, duplicate key và escaped characters.

Quy tắc:

- skew tối đa 5 phút.
- nonce lưu TTL để chống replay.
- body size limit.
- rate limit.
- `hmac.compare_digest`.
- email mask trong INFO log.
- API internal không phụ thuộc IP allowlist ngoài Docker network; auth chính vẫn là HMAC + replay protection.
- helper Canva **không** tái dùng `_read_signed_internal_body()` của MB vì helper MB chỉ cho loopback.

### 4.3 Khái niệm `pool`

v7 giữ `pool` để sản phẩm Bot không vô tình lấy slot của Team không đúng loại.

Ví dụ:

```text
canva_default
canva_pro
canva_business
```

Nếu v1 chỉ có một loại, mọi sản phẩm Canva dùng `canva_default`. Việc thêm field ngay từ schema tránh migration API về sau.

### 4.4 Bot -> Service

| Method | Path | Mục đích |
|---|---|---|
| `GET` | `/healthz` | API/worker/Sheets/account/team health |
| `GET` | `/stock?pool=...` | `{available, as_of, inventory_revision}`; revision được đọc **trong cùng DB snapshot** với stock |
| `POST` | `/invites` | `{order_code,email,attempt,user_ref,pool}` -> initial/new-email submit. `attempt` là khóa idempotency của email-submit, **không phải lượt mời lại**. Success trả `service_accepted_at` + `accepted_revision` |
| `GET` | `/invites/{order_code}` | current attempt + history + `reservation:{hold_state,hold_reason,hold_deadline_at,accepted_revision,team_ref,release_reason}`; tombstone `released` vẫn phải nhìn thấy được |
| `POST` | `/invites/{order_code}/reinvite` | `{email,attempt}`; chỉ hợp lệ sau ít nhất một `invite.sent` đã expired và còn trong cửa sổ 24h; Service tự tính `invite_round` tiếp theo khi lời mời thật sự được xác minh đã gửi |
| `POST` | `/invites/{order_code}/cancel` | body `{pool}`. **Serialization barrier cho refund**. Nếu order chưa có reservation: tạo released tombstone `release_reason=cancelled_before_accept` rồi trả `cancelled`; nếu `held`: verify pool + set `cancel_requested=1`/reconcile; nếu `fulfilled`: `409 already_joined`; nếu đã `released`: idempotent `cancelled` |
| `GET` | `/events?after=<seq>&limit=100` | pull event theo thứ tự seq; Bot kèm `X-Canva-Ack-Seq` là contiguous cursor đã commit trước request |

Response status public:

```text
queued
inviting
invited
revoking
joined
expired
vanished
cancelled
failed
closed
```

`queued` có thể kèm `wait_reason='waiting_capacity'` khi order đã được Service accept nhưng tạm thời không có Team usable.

`409 order_closed` là terminal admission error: `order_reservations` đã `released` (bao gồm tombstone `cancelled_before_accept`), nên Service tuyệt đối không tạo attempt/reservation mới cho `order_code` đó.

**Semantics terminal quan trọng:** `expired`/`failed` là terminal của **attempt**, không phải terminal inventory entitlement. `cancelled` luôn chứng minh order đã **đóng ở Service**: hoặc tombstone `released/cancelled_before_accept`, hoặc held reservation đã cleanup rồi `released`. `joined` có nghĩa reservation `fulfilled`.

### 4.5 Hai bộ đếm khác nhau: `attempt` và `invite_round`

Đây là invariant bắt buộc của v7.

**`attempt`**:
- tăng mỗi khi khách xác nhận một email mới để Bot gửi sang Service;
- retry do timeout/network/`no_slot` dùng **cùng attempt**;
- là khóa idempotency `(order_code, attempt)`;
- `already_member` / `email_active` trước khi có `invite.sent` kết thúc attempt đó nhưng **không tốn lượt mời lại**;
- Bot giới hạn `CANVA_MAX_EMAIL_ATTEMPTS` mặc định 5; quá giới hạn -> `review_pending/max_email_attempts`, reservation vẫn giữ, có SLA admin 12h và không auto-refund.

**`invite_round`**:
- `NULL/0` trước khi có lời mời thật;
- chỉ được gán/tăng **sau khi worker xác minh email đã xuất hiện trong Pending**, hoặc recovery xác minh Pending/Member có `click_intent_at` hợp lệ;
- round 1 là lời mời thật đầu tiên; tối đa round 3 = lần đầu + 2 reinvite;
- `first_invited_at` chỉ được set khi round 1 thật sự được gửi, và không reset ở round 2/3.

Khóa idempotency Service:

```text
(order_code, attempt)
```

Quy tắc:

- Cùng `order_code + attempt + email + pool` -> trả record/result hiện có, bao gồm `service_accepted_at + accepted_revision` gốc nếu đã accept.
- Cùng `order_code + attempt` nhưng email/pool khác -> `409 idempotency_conflict`.
- Email có active invite khác **trong cùng pool** -> `409 email_active`; explicit 409 kết thúc attempt, Bot cho nhập email mới với `attempt+1`.
- Email đang là member live trong cùng pool -> `409 already_member`; explicit 409 kết thúc attempt, Bot cho nhập email mới với `attempt+1`.
- `already_member/email_active` được phát hiện muộn trong browser fresh-scan -> attempt hiện tại `failed` với `reason` tương ứng; **chỉ release Team assignment/synthetic hold**, còn `order_reservation` giữ `held`, chuyển `team_id=NULL, hold_reason='awaiting_email'`, bump revision; **không gán `invite_round`**. Bot quay về `awaiting_email`, giữ entitlement và email tiếp theo dùng `attempt+1`.
- Không đủ capacity ở admission -> `409 no_slot`; **không kết thúc attempt**, Bot retry/backoff cùng `attempt`.
- Nếu đã accept nhưng capacity biến mất trước click -> giữ record `queued`, `wait_reason='waiting_capacity'`; attempt không đổi.
- Reinvite sau một round expired tạo `attempt+1`, nhưng round tiếp theo chỉ bị tiêu hao khi `invite.sent` thật sự xảy ra.

### 4.6 Service -> Bot event

```json
{
  "seq": 1042,
  "event_id": "evt_ab12",
  "type": "invite.joined",
  "order_code": "DH123",
  "attempt": 2,
  "invite_round": 1,
  "email": "a@b.com",
  "pool": "canva_default",
  "team_ref": "team_xxx",
  "expires_at": "2026-10-06T10:30:00+07:00",
  "hold_deadline_at": null,
  "detail": {},
  "at": "..."
}
```

Event types chính thức:

Với `invite.cancelled` tạo từ tombstone **trước first accept**, `attempt`/`invite_round` có thể `null`; `pool`, `order_code`, `hold_state='released'`, `release_reason='cancelled_before_accept'` là evidence bắt buộc.

- `invite.sent`
- `invite.joined`
- `invite.expired`
- `invite.vanished`
- `invite.waiting_capacity`
- `invite.cancelled`
- `invite.failed`
- `membership.closed`
- `inventory.changed`
- `admin.alert`

`invite.failed.detail.reason` dùng enum chuẩn hóa, tối thiểu:

```text
already_member
email_active
max_attempts
worker_error
session_error
manual_intervention
order_busy
```

`invite.waiting_capacity` chỉ emit khi **chuyển vào** trạng thái chờ capacity (không spam mỗi poll), kèm `waiting_since` và `refund_after`. Bot nhắn một lần rằng đơn đang chờ slot và sẽ đi refund protocol nếu quá SLA.
Các event làm đổi `hold_reason` nên kèm `hold_deadline_at` khi có để Bot mirror deadline bền; GET là nguồn reconcile nếu event bị trễ/mất.

`inventory.changed` emit khi một thao tác vận hành làm thay đổi sellability tức thời (`ops_paused`, health/team disable runtime, capacity override đã sync...). Event kèm `{pool, inventory_revision, reason}`; Bot primary lập tức invalidates/refresh pool cache thay vì chờ poll 60s.

Service giữ event trong outbox và retry webhook với backoff. Pull vẫn là đường phục hồi cuối cùng.

### 4.7 Cursor event không được mất gap

Webhook và pull đều gọi `apply_canva_event()`, nhưng chỉ **pull** được advance cursor.

```text
webhook seq=1042 đến trước
-> process + dedupe event_id
-> KHÔNG đổi last_pull_seq

pull after=1040
-> nhận 1041,1042,... theo seq
-> 1042 đã seen -> no-op
-> chỉ sau khi toàn batch contiguous commit thành công mới advance last_pull_seq
```

Không dùng `max(seq_seen)` làm cursor.

### 4.8 Ack và retention event

`events` không được tăng vô hạn.

- Bot gửi `X-Canva-Ack-Seq=<last_pull_seq>` khi pull, hoặc endpoint ack tương đương.
- Service lưu `bot_ack_seq = max(bot_ack_seq, ack)` sau khi xác thực.
- Sau retention mặc định 7-30 ngày, Service có thể xoá event có `seq <= bot_ack_seq`.
- Không dựa riêng vào `delivered_at` webhook để purge, vì event có thể đã được nhận qua pull mà webhook chưa thành công.
- Backup/diagnostic retention có thể dài hơn audit business nếu cần.

## 5. Mô hình dữ liệu

## 5.1 Canva Service DB

v7 giữ mô hình tách **account/session đăng nhập** khỏi **Team/Workspace bán slot**.

### `accounts`: identity đăng nhập + cookie

```sql
CREATE TABLE accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT NOT NULL,
  owner_email TEXT,
  owner_name TEXT,

  storage_state TEXT NOT NULL,            -- encrypted CANVA_SECRET_KEY
  session_meta TEXT,                      -- UA/locale/timezone/viewport/captured_at/ip
  cookie_hash TEXT,                      -- hash storage_state hiện tại sau rotation
  sheet_cookie_hash TEXT,                -- hash raw cookie gần nhất đã đọc từ Sheet; tách khỏi cookie_hash
  session_status TEXT NOT NULL DEFAULT 'none',
  health TEXT NOT NULL DEFAULT 'unknown', -- ok|session_expired|need_session|captcha|suspended|unknown
  health_note TEXT,
  last_keepalive_at TEXT,

  sheet_row INTEGER,
  sheet_synced_at TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);
```

Không dùng `owner_email UNIQUE` làm identity tài nguyên bán slot. Một owner có thể quản lý nhiều Team.

### `teams`: tài nguyên bán slot

```sql
CREATE TABLE teams (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL REFERENCES accounts(id),

  external_team_id TEXT,                  -- stable Canva Team/Workspace/Org ID nếu P0 đọc được
  team_name TEXT NOT NULL,
  plan_name TEXT,
  pool TEXT NOT NULL DEFAULT 'canva_default',

  capacity_detected INTEGER,
  capacity_override INTEGER,

  members_count INTEGER NOT NULL DEFAULT 0,
  pending_count INTEGER NOT NULL DEFAULT 0,
  members_snapshot TEXT,                  -- email/hash theo policy
  pending_snapshot TEXT,

  profile_synced_at TEXT,
  sheet_enabled INTEGER NOT NULL DEFAULT 0, -- cột Bật từ Sheet
  ops_paused INTEGER NOT NULL DEFAULT 0,    -- emergency runtime flag từ Admin UI; không sync Sheet
  baseline_members_snapshot TEXT,           -- normalized hashes của members tại lần enable bán gần nhất
  baseline_captured_at TEXT,
  health TEXT NOT NULL DEFAULT 'unknown',
  health_note TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);

CREATE UNIQUE INDEX uq_team_external
ON teams(external_team_id)
WHERE external_team_id IS NOT NULL;

CREATE TABLE member_allowlist (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  team_id INTEGER NOT NULL REFERENCES teams(id),
  email_key TEXT NOT NULL,                 -- HMAC/hash của normalized email để match mà không cần thêm plaintext
  note TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  sheet_row INTEGER,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT,
  UNIQUE(team_id, email_key)
);
```

Nếu P0 không tìm được stable Team ID, fallback tạm thời:

```text
(account_id, normalized_team_name)
```

nhưng phải ghi `identity_quality='fallback'` và cảnh báo admin nếu tên Team đổi. Không quay lại dùng `owner_email` làm khóa Team.

### `order_reservations`: entitlement inventory bền theo order

Đây là authority inventory sau lần Service accept đầu tiên. Trước first accept, bảng này cũng có thể chứa **released tombstone** để đóng order đã refund. **Không chuyển entitlement ngược về Bot bằng event.**

```sql
CREATE TABLE order_reservations (
  order_code TEXT PRIMARY KEY,
  pool TEXT NOT NULL,
  team_id INTEGER REFERENCES teams(id),

  hold_state TEXT NOT NULL,                -- held|fulfilled|released
  hold_reason TEXT NOT NULL,               -- active|waiting_capacity|awaiting_email|expired_choice|review_pending|refund_pending|cancelled_before_accept

  -- NULL chỉ với cancel tombstone tạo trước first accept.
  service_accepted_at TEXT,
  accepted_revision INTEGER,
  waiting_since TEXT,
  hold_deadline_at TEXT,
  fulfilled_at TEXT,
  released_at TEXT,
  release_reason TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,

  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);

CREATE INDEX idx_order_reservation_pool_hold
ON order_reservations(pool, hold_state, service_accepted_at);
```

Lifecycle:

```text
Bot local hold
   ↓ first successful /invites admission (atomic create + revision bump)
order_reservation: held
   ├─ assigned synthetic -> physical Pending -> physical Member
   ├─ Team/capacity mất -> held + waiting_capacity + team_id NULL
   ├─ pre-send email fail -> held + awaiting_email + team_id NULL
   ├─ invite expired/revoked -> held + expired_choice + team_id NULL
   ├─ vanished/review -> held + review_pending (conservative; may be assigned/unassigned)
   ├─ joined verified -> fulfilled   # physical Member now owns capacity
   └─ explicit cancel safe -> released # refund may proceed
```

Các transition làm thay đổi sellable inventory phải update reservation + browser snapshot liên quan + bump `inventory_revision` **trong cùng transaction**. `expired` chỉ kết thúc side-effect của một invite round; **không** đồng nghĩa entitlement inventory được release.

Subsequent email attempts/reinvites của cùng order dùng lại đúng một `order_reservation`; không tạo hold thứ hai và không cần mua lại capacity đã reserve.

**Cancel tombstone:** Bot gửi `pool` trong `/cancel`; Service có thể tạo row `hold_state='released', hold_reason='cancelled_before_accept', release_reason='cancelled_before_accept'` với `service_accepted_at/accepted_revision=NULL`. Unique PK `order_code` biến row này thành hàng rào serialization: POST `/invites` đến sau phải trả `409 order_closed`, không được resurrect order. `pool` ở tombstone dùng cho audit/validation, nhưng `order_code` mới là khóa đóng tuyệt đối.

### `invites`: lifecycle attempt/order trong service

Một `order_code` có nhiều **attempt** nhưng chỉ **một** `order_reservation`. Attempt là lifecycle thao tác/email; reservation mới là authority inventory. Chỉ attempt nào thật sự gửi được lời mời mới có `invite_round`.

```sql
CREATE TABLE invites (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_code TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  invite_round INTEGER,                    -- NULL cho tới khi invite thật sự được xác minh đã gửi; bình thường 1..3, >3 chỉ anomaly evidence
  candidate_round INTEGER,                 -- persist trước click_intent để crash recovery không phải suy luận lại
  email TEXT NOT NULL,
  pool TEXT NOT NULL,

  team_id INTEGER REFERENCES teams(id),   -- snapshot/audit của Team attempt; inventory authority nằm ở order_reservations.team_id
  status TEXT NOT NULL,
  wait_reason TEXT,                        -- waiting_capacity|...
  failure_reason TEXT,                     -- already_member|email_active|...
  policy_violation TEXT,                   -- NULL bình thường; vd round_limit_breach nếu side-effect bất khả thi đã xảy ra

  first_invited_at TEXT,                   -- set khi invite_round=1 thật sự sent; copy sang round sau
  failed_at TEXT,
  invited_at TEXT,
  expires_at TEXT,
  joined_at TEXT,
  vanished_at TEXT,
  review_started_at TEXT,
  closed_at TEXT,

  worker_attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  user_ref TEXT,

  -- crash-safe browser side-effect
  operation_kind TEXT,                     -- invite|revoke|scan|null
  operation_started_at TEXT,
  click_intent_at TEXT,                    -- commit SAU fresh-scan, TRƯỚC click Invite
  lease_until TEXT,
  worker_id TEXT,
  last_reconcile_at TEXT,

  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT,

  UNIQUE(order_code, attempt)
);

CREATE INDEX idx_invites_status ON invites(status, expires_at);
CREATE INDEX idx_invites_team_status ON invites(team_id, status);
CREATE INDEX idx_invites_order_round ON invites(order_code, invite_round);

-- Một order chỉ có tối đa một attempt side-effect-active.
CREATE UNIQUE INDEX uq_active_attempt_order
ON invites(order_code)
WHERE status IN ('queued','inviting','invited','revoking','vanished');

-- Một email có tối đa một invite đang chạy trong cùng pool.
CREATE UNIQUE INDEX uq_active_email_pool
ON invites(pool, email)
WHERE status IN ('queued','inviting','invited','revoking','vanished');

-- Một membership live trong cùng pool không được bán lần hai.
CREATE UNIQUE INDEX uq_joined_email_pool
ON invites(pool, email)
WHERE status='joined';

-- Một order không thể có hai attempt cùng mang một invite_round thật.
CREATE UNIQUE INDEX uq_order_invite_round
ON invites(order_code, invite_round)
WHERE invite_round IS NOT NULL;
```

Giới hạn round là **admission policy trước browser side-effect**, không phải điều kiện để từ chối ghi nhận sự thật sau click:

1. ở `/reinvite`/new-email admission, Service tính `candidate_round = 1 + MAX(invite_round)`; nếu `candidate_round > 3` -> từ chối **trước khi queue side-effect** (`409 reinvite_limit`);
2. ngay trong transaction trước `click_intent_at`, worker tính lại `candidate_round`, assert `<=3`, rồi persist `candidate_round` trên attempt cùng `click_intent_at`; nhờ unique one-active-attempt/order, đây là barrier cuối trước click;
3. sau khi Pending/Member recovery xác minh lời mời đã thật sự tồn tại, transaction gán `invite_round=candidate_round` nếu row chưa có;
4. nếu round 1 -> set `first_invited_at=invited_at`; nếu round 2/3 -> copy mốc round 1;
5. set `invited_at/expires_at`, emit `invite.sent`;
6. **nếu assertion bất khả thi bị vi phạm sau side-effect** (ví dụ bug/manual race làm round quan sát được `>3`), vẫn phải persist lời mời thật với round quan sát được, set `policy_violation='round_limit_breach'`, `admin.alert`, và giữ TTL/revoke bình thường. Không bao giờ bỏ ghi nhận một lời mời đang sống trên Canva;
7. tất cả trong cùng transaction để crash/retry không tiêu hao round hai lần.

`closed` giải phóng unique membership vì email không còn member. `failed/cancelled/expired` của **attempt** không quyết định inventory entitlement; `order_reservations` mới quyết định hold/fulfilled/released.

### `inventory_meta`: revision chống snapshot race

```sql
CREATE TABLE inventory_meta (
  id INTEGER PRIMARY KEY CHECK(id=1),
  revision INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO inventory_meta(id, revision) VALUES (1, 0);
```

Mọi transaction Service làm thay đổi sellable inventory/hold phải `UPDATE inventory_meta SET revision=revision+1 WHERE id=1` **trong cùng transaction**. `/stock` đọc stock + revision trong cùng read snapshot. `/invites` trả revision sau commit hold. Vì vậy một `/stock` request bắt đầu trước commit Invite không thể giả vờ mới chỉ vì response trả muộn hơn.

### `events`, `audit`, `api_nonces`

```sql
CREATE TABLE events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE NOT NULL,
  type TEXT NOT NULL,
  payload TEXT NOT NULL,
  delivered_at TEXT,
  next_try_at TEXT,
  tries INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  invite_id INTEGER,
  account_id INTEGER,
  team_id INTEGER,
  kind TEXT,
  detail TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE api_nonces (
  nonce TEXT PRIMARY KEY,
  expires_at TEXT NOT NULL
);
```

---

## 5.2 Bot DB

```sql
ALTER TABLE products ADD COLUMN delivery_type TEXT NOT NULL DEFAULT 'keys';
ALTER TABLE products ADD COLUMN canva_pool TEXT;

CREATE TABLE IF NOT EXISTS canva_orders (
  order_code TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  product_id INTEGER NOT NULL,
  bot_profile TEXT NOT NULL DEFAULT 'primary',
  pool TEXT NOT NULL DEFAULT 'canva_default',

  state TEXT NOT NULL,
  email TEXT,
  attempt INTEGER NOT NULL DEFAULT 1,      -- email-submit idempotency counter
  invite_round INTEGER NOT NULL DEFAULT 0, -- 0 trước invite.sent; bình thường 1..3; >3 chỉ mirror anomaly đã xảy ra thật

  email_deadline TEXT,
  first_submit_at TEXT,                      -- set/commit TRƯỚC network call đầu tiên; NULL = Service chắc chắn chưa được submit
  hold_deadline_at TEXT,                     -- deadline của state/hold hiện tại nếu có

  first_invited_at TEXT,
  service_accepted_at TEXT,
  accepted_revision INTEGER,
  expires_at TEXT,
  waiting_capacity_since TEXT,
  review_started_at TEXT,

  transport_retries INTEGER NOT NULL DEFAULT 0,
  next_submit_at TEXT,
  last_error TEXT,

  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS canva_event_seen (
  event_id TEXT PRIMARY KEY,
  seq INTEGER NOT NULL,
  processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canva_sync (
  k TEXT PRIMARY KEY,
  v TEXT
);

CREATE TABLE IF NOT EXISTS canva_notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedupe_key TEXT UNIQUE NOT NULL,
  order_code TEXT,
  user_id INTEGER,
  bot_profile TEXT,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at TEXT,
  last_error TEXT,
  sent_at TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
```

`canva_sync` chứa ít nhất:

```text
last_pull_seq
stock_cache:<pool>
stock_at:<pool>
stock_revision:<pool>
```

---

## 6. Mô hình tồn kho v7

Đây là nền correctness inventory kế thừa từ v5 và được siết thêm ở admission/backlog trong v7.

### 6.1 Ba lớp giữ quyền bán

**Lớp A - pending payment reservation ở Bot**

Order `status='pending_payment'` giữ slot theo **pool**. Việc tạo pending order phải diễn ra trong `BEGIN IMMEDIATE`, re-check available sau khi lấy write lock, rồi mới INSERT.

**Lớp B - paid local/shadow reservation ở Bot trước handoff**

Bot chỉ giữ inventory authority khi Service **chưa** accept order, cộng một shadow bridge ngắn sau accept:

```text
holds_local_reservation(canva_order, stock_revision_pool):
  if terminal delivered/refunded:
      false

  if accepted_revision IS NULL:
      # Service chưa từng commit order_reservation
      true cho paid entitlement chưa terminal

  if stock_revision_pool < accepted_revision:
      # shadow bridge cho tới snapshot chắc chắn thấy Service reservation
      true

  return false
```

Vì Service giữ `order_reservation` xuyên suốt sau accept, Bot **không cần** bật lại local inventory hold chỉ vì state đổi sang `failed`, `expired` hay `review_pending`. Đây là điểm đóng race event-latency: stock correctness không phụ thuộc event Service -> Bot tới nhanh hay chậm.

**Lớp C - Service `order_reservation` + physical state**

Từ transaction accept đầu tiên cho tới terminal financial/inventory resolution:

- `hold_state='held'`: order còn entitlement một slot;
- `hold_state='fulfilled'`: khách đã `joined`; physical Member chiếm slot;
- `hold_state='released'`: Service đã xác minh an toàn cancel; entitlement slot hết, Bot có thể refund.

Một held reservation có thể:

- được assign Team và là synthetic hold nếu chưa xuất hiện Pending/Member;
- được physical Pending đại diện;
- tạm unassigned ở pool (`waiting_capacity`, `awaiting_email`, `expired_choice`, `review_pending`) nhưng **vẫn trừ stock**.

### 6.2 Công thức stock phía Bot

Service trả:

```text
service_stock_cache(pool) + stock_at(pool) + stock_revision(pool)
```

Bot bán được:

```text
available_to_sell(pool)
= max(
    service_stock_cache(pool)
    - pending_payment_qty(pool)
    - local_pre_handoff_or_shadow(pool, stock_revision),
    0
  )
```

`pending_payment_qty` và local shadow tính **theo pool**.

Ví dụ handoff:

```text
stock snapshot: revision=100, available=1
Bot paid local hold A => UI available=0
Service first-accept A: create order_reservation(held) + bump -> accepted_revision=101
Bot vẫn cache revision=100 => shadow A vẫn trừ
Bot nhận /stock revision>=101 => shadow bỏ
Service order_reservation vẫn giữ entitlement => không có khe đếm 0 lần
```

Sau đó nếu attempt A `expired` hoặc `failed` trước send, Service **không release order_reservation**. Vì vậy `/stock` không tăng chỉ vì event `invite.expired/failed` chưa tới Bot.

### 6.3 Công thức stock phía Service, không double-count

Định nghĩa:

```text
capacity = capacity_override ?? capacity_detected
physical_used = Members đọc thật
physical_pending = Pending đọc thật

synthetic_assigned_hold = held order_reservation assign vào Team usable
                          nhưng entitlement chưa xuất hiện trong Members/Pending

unassigned_entitlement_hold = held order_reservation chưa được physical state đại diện
                              và hiện không có usable Team assignment
                              (waiting_capacity, awaiting_email, expired_choice,
                               review_pending, hoặc assigned Team đã unusable trước side-effect)
```

Team:

```text
team_free = max(0, capacity - physical_used - physical_pending - synthetic_assigned_hold)
```

Pool raw free:

```text
pool_raw_free = SUM(team_free của Team `sheet_enabled=1 AND ops_paused=0`
                    và health/session usable trong pool)
```

Pool có thể bán **order mới chưa có reservation**:

```text
pool_stock = max(0, pool_raw_free - unassigned_entitlement_hold)
```

Không trừ held reservation lần hai nếu entitlement đã được physical Pending/Member đại diện. Khi một held reservation chuyển giữa:

```text
unassigned hold <-> assigned synthetic hold <-> physical Pending
```

việc update snapshot/reservation + bump revision phải atomic hoặc overlap bảo thủ.

**Quan trọng:** `fulfilled` reservation không trừ synthetic vì Member thật đã được quan sát; `released` không trừ gì. `expired` attempt vẫn có reservation `held`, thường chuyển thành `expired_choice + team_id=NULL`, nên seat vừa revoke không bị bán cho order khác trong khi khách còn quyền reinvite/refund.

### 6.4 Freshness inventory

Không dùng hard-stale 300 giây cho tất cả Team.

- background refresh target: 30-60 phút;
- hard stale mặc định: 6 giờ, P0 đo rồi có thể giảm;
- trước Invite/Revoke luôn fresh-scan;
- account/session error -> Team đóng góp 0 ngay;
- admin manual changes có thể làm snapshot overstate. Fresh-scan trước click ngăn physical oversell; nếu capacity đã co lại sau khi khách paid thì order cũ vào `waiting_capacity`, không bán vượt và không silently fail.

### 6.5 Reservation conservation trong Bot DB - bắt buộc nguyên tử

Đây là blocker phát hiện thêm khi đối chiếu repo hiện tại.

Hiện code có nhiều flow:

```text
pending_payment -> paid COMMIT
sau đó mới await deliver_product()
```

Nếu tạo `canva_orders` ở `deliver_product()`, giữa hai bước có khe:

```text
pending reservation đã biến mất
paid reservation chưa tồn tại
```

và stock tăng ảo.

**v7 bắt buộc:** helper transaction-level, ví dụ:

```text
_ensure_canva_paid_reservation_tx(con, order/product, bot_profile)
```

được gọi **trước commit payment success**.

Các flow:

```text
Bank/Admin/Binance/BEP20:
BEGIN IMMEDIATE
  verify pending order
  UPDATE orders pending_payment -> paid
  INSERT OR IGNORE canva_orders(awaiting_email, pool, ...)
  ... accounting writes ...
COMMIT
```

Wallet immediate:

```text
BEGIN IMMEDIATE
  re-check Canva available theo pool dưới write lock
  debit wallet
  INSERT orders(status=paid)
  INSERT canva_orders(awaiting_email)
  accounting writes
COMMIT
```

Pending payment creation:

```text
BEGIN IMMEDIATE
  re-check available_to_sell(pool) dưới write lock
  nếu hết -> rollback + báo hết hàng
  INSERT orders(status=pending_payment)
COMMIT
```

`deliver_product()` với Canva sau đó chỉ **khởi động UX/notification/idempotent repair**, không phải nơi đầu tiên đảm bảo reservation correctness.

Có sweeper/reconcile nhỏ để phát hiện legacy/manual anomaly: Canva order `paid|processing` nhưng thiếu `canva_orders` -> tạo repair reservation + alert. Đây là phòng thủ, không thay thế atomic payment transition.

### 6.6 Handoff Bot -> Service

```text
Bot submitting                    -> local reservation giữ
Service COMMIT invite queued + bump inventory revision -> accepted_revision cố định
HTTP 202/idempotent response      -> Bot accepted + lưu accepted_revision (+ accepted_at audit)
Bot shadow-hold nếu stock_revision < accepted_revision
fresh /stock revision >= accepted_revision -> shadow hold bỏ; Service snapshot chịu trách nhiệm
```

Nếu HTTP response mất, Bot vẫn `submitting` và retry; Service trả cùng record + cùng `service_accepted_at/accepted_revision`.

Không còn phát biểu "Bot accepted là bỏ local reservation ngay".

## 7. Luồng nghiệp vụ chi tiết

### 7.1 Payment -> reservation nguyên tử -> hỏi email

Reservation paid được tạo **trong transaction thanh toán** theo §6.5, không chờ `deliver_product()`.

Sau commit, `deliver_product()` rẽ Canva trước `_autobuy_refill()`:

1. đọc `canva_orders` đã tồn tại;
2. nếu retry thì không tạo row mới/reset deadline;
3. set/giữ `orders.status='processing'` theo transition hợp lệ;
4. gửi prompt nhập email nếu chưa gửi;
5. `email_deadline = paid_at + 24h` hoặc mốc tương đương cố định, không reset bởi restart/retry.

Nếu flow legacy/manual làm order paid mà thiếu reservation, idempotent repair tạo row + alert, nhưng invariant chuẩn vẫn là transaction payment đã tạo sẵn.

### 7.2 Nhập và xác nhận email

- normalize **chỉ** `strip + lower`.
- **không** gộp dấu chấm Gmail, không bỏ `+tag`, không rewrite alias; Canva xử lý theo email cụ thể.
- validate syntax/length.
- lưu DB, không chỉ `ctx.user_data`.
- xác nhận `✅ Đúng / ✏️ Nhập lại`.
- nhập sai/quá `CANVA_MAX_EMAIL_ATTEMPTS` -> support/admin, reservation vẫn giữ; chuyển review state có SLA 12h + reminder, không giữ vô hạn.
- `email_deadline` là 24h từ lúc paid/chờ nhập email; khác với reinvite window 24h ở §7.16.
- sau first Service accept, mỗi lần pre-send failure đưa Bot về `awaiting_email` phải set `hold_deadline_at = min(now+24h, first_invited_at+24h nếu đã có round 1)`.

### 7.3 Submit outbox phía Bot

Sau mỗi lần khách **xác nhận một email mới**:

```text
state='submitting'
email=<confirmed>
attempt = previous_attempt + 1   # trừ submit đầu tiên dùng attempt=1
next_submit_at=now
```

Retry do network/timeout/`409 no_slot` **không tăng attempt**. Chỉ một email confirmation mới hoặc user bấm Reinvite mới tăng attempt.

Chỉ `primary` chạy `_canva_submit_loop`.

**Trước network call đầu tiên của order**, Bot atomically set `first_submit_at=COALESCE(first_submit_at, now)` trong cùng transaction claim submit. Đây là durable `ever_submitted` bit. Từ khi field này khác NULL, refund **bắt buộc** đi qua `/cancel`, kể cả `GET /invites/{order}` tạm thời trả not-found.

- `202` / idempotent existing -> **chỉ** transition `submitting -> accepted` khi state guard vẫn còn `submitting`. Lưu `service_accepted_at + accepted_revision` của **order_reservation**; attempt giữ nguyên. Subsequent attempt của order đã có held reservation trả lại cùng reservation identity/revision; không tạo hold mới.
- Nếu response `202` quay về sau khi Bot đã chuyển order sang `refund_pending`, handler **không được ghi ngược `accepted`**. Nó chỉ lưu evidence cần thiết (nếu thiếu) rồi đánh thức/tiếp tục `/cancel`; refund protocol giữ quyền ưu tiên.
- response có `pool_stock/as_of/inventory_revision` -> cache update theo luật revision đơn điệu §7.18.
- `409 email_active` / `409 already_member` -> attempt hiện tại kết thúc **không tốn `invite_round`**; Bot chuyển `awaiting_email`, báo lý do và giữ reservation. Email mới dùng `attempt+1`.
- `409 no_slot` -> giữ `submitting`, giữ reservation, retry/backoff **cùng attempt**.
- network/5xx -> giữ `submitting`, retry **cùng attempt**.
- số email-attempt > `CANVA_MAX_EMAIL_ATTEMPTS` (mặc định 5) -> `review_pending/max_email_attempts`, set SLA 12h + admin reminder; không tự thả entitlement và không auto-refund.
- quá 15m no-slot/transport -> admin alert.
- quá `CANVA_NO_SLOT_REFUND_HOURS`/submit threshold -> refund protocol. Nếu `first_submit_at IS NOT NULL`, **không dùng GET để quyết định direct refund**; luôn chuyển `refund_pending` rồi gọi `/cancel` để tạo/resolve reservation hoặc tombstone trước khi cộng ví.

`transport_retries` chỉ đếm retry kỹ thuật; không dùng để tính `attempt` và không ảnh hưởng quyền reinvite.

### 7.4 Service nhận `/invites`: first admission vs subsequent attempt

Trong transaction, trước hết resolve `order_reservations(order_code)`.

- Nếu đã có row `hold_state='released'` -> `409 order_closed`, kể cả đó là tombstone tạo trước first accept. Không tạo attempt, không reopen reservation.
- `/invites` và `/cancel` phải serialize trên cùng PK/SQLite write transaction: nếu cancel tombstone commit trước thì invite thua bằng `order_closed`; nếu invite first-accept commit trước thì cancel nhìn thấy `held` và đi cleanup protocol.

#### Case A - order **chưa có** Service reservation

1. validate `(order_code, attempt)` idempotency.
2. normalize/chặn `email_active` + live `already_member`.
3. tính:

```text
available_for_new_accept = max(0, pool_raw_free - unassigned_entitlement_hold)
```

4. nếu `<=0` -> `409 no_slot`; Bot tiếp tục giữ local reservation và retry cùng attempt.
5. nếu >0 -> chọn Team usable; **trong cùng transaction**:
   - tạo `order_reservation(hold_state='held', hold_reason='active', team_id=...)`;
   - tạo attempt `queued`;
   - tạo synthetic assigned hold;
   - bump `inventory_revision`;
   - set `service_accepted_at + accepted_revision` trên reservation.
6. commit -> `202`.

Đây là **hành động duy nhất** chuyển inventory authority từ Bot sang Service.

#### Case B - order đã có `order_reservation` `held`

Email mới/reinvite **không cần admission capacity mới** và không tạo reservation thứ hai.

1. validate `(order_code, attempt)` idempotency + order/pool match.
2. nếu order còn attempt active khác (`queued|inviting|invited|revoking|vanished`) -> `409 order_busy`; không tạo attempt song song.
3. chặn email conflict/member như bình thường.
4. tạo attempt mới gắn cùng reservation.
5. nếu reservation đang có usable Team/capacity -> queue với Team đó hoặc reassign theo scheduler.
6. nếu reservation đang unassigned -> attempt `queued`, `wait_reason='waiting_capacity'`; reservation vẫn là committed pool-level hold.
7. trả `202` với `service_accepted_at + accepted_revision` gốc của reservation.

#### Priority / assignment

Scheduler gán held reservation cần Team theo:

```text
ORDER BY service_accepted_at ASC, order_code ASC
```

Mỗi lần capacity xuất hiện, reservation cũ được assign trước. Chuyển `unassigned_entitlement_hold -> synthetic_assigned_hold` phải atomic và không thay đổi tổng số entitlement đã reserve.

Ví dụ N2:

```text
pool_raw_free=1
unassigned_entitlement_hold=1 của order cũ
order mới chưa có reservation tới
=> available_for_new_accept=0
=> order mới 409 no_slot
=> capacity dành cho reservation cũ
```

Nếu Team của attempt đã accepted sau đó chết/full trước click:

```text
order_reservation.team_id = NULL
order_reservation.hold_reason = waiting_capacity
attempt.team_id = NULL
attempt.status = queued
attempt.wait_reason = waiting_capacity
```

Service emit `invite.waiting_capacity` một lần. Quá SLA 2h -> Bot bắt đầu refund/cancel protocol; **reservation chỉ release khi cancel an toàn**, không tự release khi timeout.

### 7.5 Browser worker: fresh-scan + write-ahead intent + click

Scheduler claim atomic:

```text
queued -> inviting
operation_kind='invite'
operation_started_at=now
lease_until=...
worker_id=...
```

Worker:

1. `ensure_session(account)`.
2. fresh-scan đúng Team People page; update Members/Pending/capacity.
3. Nếu Team full/health lỗi -> release assignment sang `waiting_capacity`, thử Team khác; không click.
4. **Nếu email đã ở Members trước intent của order này -> `failed/already_member` hoặc API-level `already_member`; tuyệt đối không đánh `joined`.** Nếu failure xảy ra sau first accept, attempt kết thúc nhưng `order_reservation` vẫn `held`; chuyển về pool-level `awaiting_email` nếu không còn live side-effect.
5. Nếu email đã ở Pending:
   - nếu đây là recovery của chính order/attempt có evidence trước đó -> reconcile `invited`;
   - nếu Pending không thuộc order hiện tại -> `email_active`, không click; attempt fail nhưng existing `order_reservation` vẫn held, không release capacity.
6. Khi email chưa ở Members/Pending, trong **cùng transaction trước side-effect**: tính lại `candidate_round = 1 + MAX(invite_round)`; nếu `>3` thì kết thúc admission/policy **trước click**, không ghi `click_intent_at`. Nếu hợp lệ, commit `candidate_round` + `click_intent_at=now` trên attempt.
7. click Invite.
8. xác minh email xuất hiện Pending.
9. DB transaction gán `invite_round=candidate_round` **chỉ lúc này** (hoặc recovery tương đương), set `invited_at=now`, `expires_at=now+30m`, `first_invited_at` theo §4.5, clear lease. Nếu side-effect thật tồn tại nhưng candidate bất ngờ >3 do bug/race, vẫn ghi nhận + policy violation + alert để còn revoke; không discard physical truth.
10. emit `invite.sent` kèm `attempt` + `invite_round`.

`click_intent_at` là write-ahead evidence rằng order này đã bước vào cửa sổ side-effect. Nó không chứng minh click chắc chắn đã xảy ra, nên recovery vẫn phải đọc trạng thái thật.

### 7.6 Recovery khi worker/service chết giữa Invite

Stale:

```text
status='inviting' AND lease_until < now
```

Reconcile:

```text
email ∈ Members
  AND click_intent_at IS NOT NULL
  -> recover/persist `invite_round` từ `candidate_round`, rồi joined + reservation fulfilled (recovery hợp lệ)

email ∈ Members
  AND click_intent_at IS NULL
  -> already_member/failed, KHÔNG joined

email ∈ Pending
  AND click_intent_at IS NOT NULL
  -> invited, dùng `candidate_round` đã persist trước click để gán/recover `invite_round`
  -> nếu invited_at thiếu, dùng operation_started_at/click_intent_at bảo thủ; không dùng restart time

email không ở Members/Pending
  -> worker_attempts++
  -> clear stale intent theo audit policy
  -> queued/retry hoặc waiting_capacity
  -> hết worker retry -> attempt failed/review tùy lỗi; order_reservation vẫn held cho tới explicit cancel/join
```

Không blind retry click Invite.

### 7.7 Import cookie/session

Service tuyệt đối không tự login.

Nếu browser:

- redirect login Canva,
- thấy nút Log in,
- chuyển `accounts.google.com`,
- captcha/challenge,

thì dừng ngay và đổi health.

Không gõ credential, không thử bypass.

Cách nhập session:

1. `tools/capture_session.py` trên máy admin.
2. paste/upload qua Admin UI.
3. paste cookie vào Google Sheets.

Nhận 4 format:

- Playwright storage_state JSON.
- Cookie-Editor JSON.
- Netscape `cookies.txt`.
- `Cookie:` header.

Chỉ giữ cookie domain Canva cần thiết.

### 7.8 Import session -> đọc account và Teams

Sau import:

1. parse + validate format.
2. mã hoá storage state.
3. worker test session.
4. đọc owner email/name.
5. discover các Team/Workspace account nhìn thấy.
6. với từng Team:
   - stable Team/Workspace ID nếu UI/URL/network data đọc được hợp lệ.
   - team name.
   - plan.
   - capacity nếu có.
   - Members.
   - Pending.
7. UPSERT account/session.
8. UPSERT Teams theo `external_team_id`; fallback `(account_id, normalized_team_name)` nếu P0 chưa tìm được ID.
9. health ok.

Nếu một account có nhiều Team, UI buộc admin chọn Team nào `enabled` và `pool` nào trước khi bán.

### 7.9 Health-check session

- Trước mỗi browser operation luôn `ensure_session`.
- Background health-check nhẹ 1 lần/ngày ± jitter.
- Phiên chết -> account health != ok -> tất cả Teams thuộc account rời stock ngay.
- queued jobs có thể reassign sang Team/account khác cùng pool nếu chưa phát sinh side-effect.

### 7.10 Sheets sync - nguồn chỉnh admin duy nhất ở v1

Để tránh conflict hai chiều, v1 chốt:

> **Google Sheets là nơi duy nhất sửa các cột admin metadata:** `Pool`, `Bật`, `Tổng slot (ghi đè)`, label tùy cấu hình. Admin UI chỉ hiển thị các giá trị này và có link/hướng dẫn sang Sheet; UI không ghi chúng trực tiếp. **Ngoại lệ có chủ đích:** Admin UI có `ops_paused`, là emergency runtime flag riêng, không phải metadata và không sync với Sheet.

Admin UI vẫn được phép thực hiện action vận hành không phải metadata conflict: import session, sync now, reconcile, revoke/cancel có state machine, xem audit, và bật/tắt `ops_paused`. Team sellable chỉ khi `sheet_enabled=1 AND ops_paused=0`. Mọi thay đổi `ops_paused` ghi audit và có action "Pause tất cả Team của session" khi nghi lộ cookie. Transaction toggle phải **bump `inventory_revision` + emit `inventory.changed`**; Service admission áp dụng flag ngay, Bot primary nhận event để refresh/invalidate cache ngay thay vì chờ vòng 60s.

#### Tab `Sessions`

| Cột | Ai ghi |
|---|---|
| Nhãn | admin/Sheet |
| Cookie | admin/Sheet |
| Email chủ | service |
| Session status | service |
| Đồng bộ lúc | service |

#### Tab `Teams`

| Cột | Ai ghi | Nội dung |
|---|---|---|
| Session | service | account liên quan |
| Team ID | service | stable ID nếu có |
| Team/Business | service | tên |
| Pool | **admin/Sheet** | loại sản phẩm |
| Bật | **admin/Sheet** | metadata cho bán (`sheet_enabled`) |
| Ops paused | service/UI | emergency pause runtime, **không sync Sheet** |
| Tổng slot (ghi đè) | **admin/Sheet** | optional |
| Trống/Tổng | service | stock physical/synthetic |
| Members/Pending | service | count |
| Trạng thái | service | ok/error |
| Đồng bộ lúc | service | timestamp |

#### Tab `Allowlist` - baseline/known members cho anomaly detection

| Cột | Ai ghi | Nội dung |
|---|---|---|
| Team ID | admin/Sheet | Team áp dụng |
| Email | admin/Sheet | member hợp lệ không do một order `joined` quản lý |
| Ghi chú | admin/Sheet | owner/staff/manual seat/... |
| Bật | admin/Sheet | dùng/không dùng |

Service normalize lower+strip rồi lưu hash/mapping cần thiết cho reconcile. Ngoài Allowlist, lúc Team chuyển từ `Bật=0 -> 1`, service chụp **baseline members** hiện tại vào `baseline_members_snapshot/baseline_captured_at`; các member đã tồn tại trước khi mở bán được coi là explained. Baseline không tự reset khi refresh bình thường; reset baseline là action explicit có audit.

Cookie sync:

- `cookie_hash` = hash storage_state hiện tại trong DB, có thể thay đổi do cookie rotation.
- `sheet_cookie_hash` = hash raw cookie **lần gần nhất đã đọc từ Sheet**.
- Chỉ import khi nội dung Sheet có hash khác `sheet_cookie_hash`, không so trực tiếp với `cookie_hash` hiện tại.
- Sau import thành công cập nhật `sheet_cookie_hash` bằng hash nội dung Sheet đã consume.
- Cookie trong DB tự rotate không làm service re-import cookie cũ từ Sheet.
- ô Sheet trống không xoá DB.
- `SHEETS_COOKIE_MODE=keep` vẫn giữ plaintext trên Sheet theo quyết định hiện tại.
- Mọi thay đổi Sheet ảnh hưởng sellability (`Bật`, `Pool`, `Tổng slot override`) phải update DB + bump `inventory_revision` trong cùng transaction và emit `inventory.changed` cho pool cũ/mới liên quan.

### 7.11 Phát hiện khách join, `vanished` và luật kết thúc review

Mỗi 45-60s ± jitter với Team đang có active invite, priority cao hơn refresh Team rảnh:

1. mở People page một lần/Team.
2. snapshot Members + Pending.
3. update physical counts.
4. với `invited/revoking`:
   - email ∈ Members -> trong cùng transaction update Members snapshot + attempt `joined` + `order_reservation.hold_state=fulfilled`; physical Member trở thành inventory authority.
   - email còn Pending -> giữ.
   - email biến mất khỏi Pending và chưa ở Members -> ghi observation, quét lại một chu kỳ fresh.
5. Sau **2 fresh scans liên tiếp** không thấy ở Pending lẫn Members -> Service chuyển attempt `vanished`, set `review_started_at`; `order_reservation` vẫn `held` (thường `hold_reason=review_pending`), emit `invite.vanished`; Bot -> `review_pending`.

Canva docs hiện tại mô tả email invitation là email-bound, nên account email khác **không nên** hoàn tất invite. P0 vẫn test web UI thật. `vanished` là anomaly state cho manual revoke/UI anomaly/eventual consistency, không phải giả định khác-email là normal case.

#### Explained-member baseline

Một member được coi là **đã giải thích được** nếu thuộc ít nhất một nhóm:

1. owner/session owner của Team;
2. email của invite đang `joined` trong hệ thống;
3. email trong Sheet tab `Allowlist` đang bật;
4. member đã tồn tại trong **baseline snapshot lúc Team được bật bán**.

Ngay trước `click_intent_at`, worker lưu evidence đủ để tính **order-specific member delta** của attempt (pre-invite snapshot/hash + timestamp/audit). Một member chỉ được coi là có thể liên quan tới attempt nếu không có trong pre-invite snapshot và xuất hiện trong cửa sổ side-effect sau `click_intent_at`. Không cần giữ plaintext dư thừa nếu có thể so bằng normalized hash.

#### Automatic resolution của `vanished`

Sau khi vào `vanished`, Service thực hiện **2 full Team reconciliations**, cách nhau ít nhất 1 chu kỳ scan:

```text
không có member mới chưa giải thích được kể từ click_intent_at
    -> auto resolve attempt `expired`
    -> order_reservation vẫn `held`, chuyển `hold_reason='expired_choice'`, team_id=NULL
    -> emit invite.expired(reason='vanished_no_member_delta')
    -> khách nhận Mời lại / Hoàn tiền bình thường; pool capacity vẫn được reservation giữ cho tới lựa chọn

có member mới chưa giải thích được
    -> flag `possible_unmatched_join`
    -> giữ `vanished` / Bot `review_pending`
    -> admin.alert
    -> CHẶN auto-refund
```

Nếu member lạ xuất hiện rồi biến mất lại, vẫn coi là `possible_unmatched_join` cho attempt đó; không auto-refund vì đã có bằng chứng capacity có thể đã được sử dụng.

#### Manual review SLA

- `CANVA_REVIEW_SLA_HOURS=12` mặc định.
- quá SLA chưa resolve -> banner đỏ + nhắc admin lại theo `CANVA_REVIEW_REMINDER_HOURS` (ví dụ 2h), không spam khách.
- khách nhận một notification: "Đơn đang được kiểm tra thủ công".
- **không tự hoàn tiền** khi có `possible_unmatched_join`, vì có nguy cơ vừa cấp slot vừa refund.
- Admin phải chọn một action có audit:
  - **Xác nhận đã vào** -> `joined`/delivered;
  - **Xác nhận chưa vào** sau fresh reconcile không còn live membership/pending -> attempt `expired`, reservation vẫn `held/expired_choice`; khách tiếp tục có Mời lại/Hoàn tiền.
  - **Khách/admin chọn refund sau cleanup** -> đi `/cancel`, chỉ `cancelled + reservation released` mới mở wallet refund.

Unknown-member detection cũng chạy trong các scan bình thường; member mới không thuộc explained baseline -> `admin.alert`, nhưng chỉ khóa refund của order nếu delta có thể liên quan tới cửa sổ side-effect của order đó.

### 7.12 Hết 30 phút -> revoke crash-safe

Scheduler claim:

```text
invited AND expires_at <= now
-> revoking
-> operation_kind='revoke'
-> lease_until=...
```

Worker:

1. fresh-scan Members/Pending.
2. nếu Members -> `joined`, không revoke.
3. nếu Pending -> click revoke.
4. xác minh Pending biến mất.
5. fresh-check Members lần cuối.
6. trong cùng transaction: update Pending snapshot, attempt -> `expired`, `order_reservation` giữ `held` nhưng chuyển `team_id=NULL, hold_reason='expired_choice'`, bump revision, clear lease, emit event.

Stale `revoking`:

```text
Members -> joined
Pending -> tiếp tục/retry revoke
không Members, không Pending -> expired + reservation held/unassigned (`expired_choice`)
```

### 7.13 Membership lifecycle sau `joined`

Periodic Team sync:

- member còn -> `joined`.
- member đã mất -> `closed`, `closed_at=now`.

`closed` chỉ giải phóng membership inventory/unique key; **không mở lại refund** cho order đã delivered.

### 7.14 Bot nhận event -> transaction -> notification outbox

Webhook và pull gọi `apply_canva_event()`.

Trong một transaction:

1. dedupe `event_id`.
2. apply `canva_orders/orders`.
3. insert `canva_event_seen`.
4. insert `canva_notifications` với `dedupe_key` ổn định.
5. commit.
6. rồi mới HTTP 2xx webhook.

Webhook không advance pull cursor.

### 7.15 Notification worker

Chỉ `primary` chạy `_canva_notification_loop`.

```text
pending notification
-> chọn token theo bot_profile của order
-> send
-> mark sent
```

Crash sau send trước mark có thể duplicate Telegram; chấp nhận at-least-once, không duplicate intent DB.

### 7.16 Mời lại, đổi email và reservation trong thời gian chờ lựa chọn

- Quyền mời: **1 lời mời thật đầu tiên + tối đa 2 lời mời lại**, tức `invite_round <= 3`.
- `invite_round` chỉ tăng khi `invite.sent` thật sự xảy ra; `already_member/email_active` trước send không tốn round.
- cửa sổ 24h tính từ `first_invited_at` của **invite_round 1**; round 2/3 không reset mốc.
- `email_deadline` 24h trước lời mời thật đầu tiên là mốc khác.
- `expired` còn quyền reinvite -> nếu Service đã accept thì **Service order_reservation tiếp tục held**; Bot local chỉ còn shadow nếu chưa quan sát accepted revision.
- khách bấm Reinvite -> nhập/xác nhận email (có thể giống hoặc khác email cũ) -> **`attempt+1`**; Service admission kiểm `candidate_round<=3` nhưng chỉ gán round mới sau `invite.sent`. Bot **không hiện/không chấp nhận đổi email song song** khi còn active attempt; `409 order_busy` được giải thích rõ cho khách.
- nếu reinvite attempt bị `already_member/email_active` trước send, khách được đổi email tiếp nếu chưa chạm `CANVA_MAX_EMAIL_ATTEMPTS`; quyền round vẫn nguyên.
- hết `invite_round`/hết cửa sổ -> Bot tự bắt đầu refund/cancel protocol; Service giữ reservation cho tới cancel an toàn rồi mới release, nên không có event-gap mất entitlement.
- nếu Bot nhận anomaly `invite_round>3`, không cho reinvite thêm; giữ TTL/revoke bình thường, alert admin, rồi đi cancel/refund sau khi physical invite đã được cleanup.
- race **Reinvite vs Refund** trên 2 thiết bị phải có `BEGIN IMMEDIATE` + state guard: chỉ một transition thắng.

### 7.16b Deadline/resolve rule cho mọi entitlement hold

Không có hold nào được tồn tại vô hạn chỉ vì khách/admin bỏ quên. Bot `primary` có sweeper bền theo DB và áp dụng bảng sau:

| Trạng thái / `hold_reason` | Hạn | Khi hết hạn |
|---|---|---|
| `awaiting_email` trước first invite/first accept | `paid_at + 24h` | bắt đầu refund; direct chỉ khi `first_submit_at IS NULL`, ngược lại qua `/cancel` |
| `awaiting_email` sau Service accept do `already_member/email_active` pre-send | `min(failed_at + 24h, first_invited_at + 24h nếu đã có round 1)` | `refund_pending` -> `/cancel` -> refund sau `cancelled` |
| `waiting_capacity` | `waiting_since + CANVA_NO_SLOT_REFUND_HOURS` (mặc định 2h) | `refund_pending` -> `/cancel` |
| `expired_choice` | `first_invited_at + 24h` | hết quyền reinvite -> `refund_pending` -> `/cancel` |
| `review_pending/possible_unmatched_join` | SLA admin 12h + reminder mỗi `CANVA_REVIEW_REMINDER_HOURS` | **không auto-refund**; admin phải resolve vì có nguy cơ slot đã được dùng |
| `review_pending/max_email_attempts` | SLA admin 12h + reminder | **không auto-refund**; admin chọn email/reset hoặc cleanup+cancel |
| `refund_pending` | không có money timeout tự ý bỏ qua Service | retry `/cancel` tới terminal `cancelled` hoặc `joined`; Service down thì tiếp tục giữ entitlement |

Mỗi transition vào hold có deadline phải persist `hold_deadline_at`/timestamp gốc trong DB, không tính từ process uptime. Sau Service accept, Service lưu deadline trên `order_reservation` và trả/kèm nó trong GET/event; Bot mirror vào `canva_orders.hold_deadline_at` và `primary` sweeper quyết định money transition. Restart không reset deadline.

### 7.17 Refund/cancel protocol, kể cả lease đang chạy

Bot trước tiên atomically chuyển:

```text
eligible_state -> refund_pending
```

Transition này xảy ra **trước** gọi `/cancel`, nên submit loop chỉ lấy `state='submitting'` và không thể tiếp tục phát request mới cho order đang refund.

**Case A - direct refund duy nhất:** `first_submit_at IS NULL`, tức Bot chưa từng bắt đầu một network submit nào sang Service. Ví dụ khách quá hạn nhập email ngay từ đầu. Khi đó direct refund an toàn.

**Case B - đã từng submit hoặc không chắc:** `first_submit_at IS NOT NULL` -> **luôn `POST /cancel`**, không dùng `GET not-found` làm bằng chứng để refund trực tiếp. `expired/failed/review_pending` không được coi là đã release.

`/cancel` là serialization barrier:

- nếu Service chưa hề có `order_reservation`: validate body `pool`, tạo tombstone `released/cancelled_before_accept` và trả terminal `cancelled`; insert `invite.cancelled` event trong cùng transaction để pull/webhook đối soát;
- nếu row `held`: set `cancel_requested`, fresh-reconcile/cleanup rồi mới release;
- nếu `fulfilled`/Member: `409 already_joined`;
- nếu đã `released`: trả idempotent `cancelled`;
- mọi delayed/retried `POST /invites` sau tombstone -> `409 order_closed` và **không có browser side-effect**.

Nếu không có active side-effect lease, Service vẫn fresh-reconcile Members/Pending trước khi release held reservation.

Nếu order chưa có reservation, Service tạo released tombstone trong một transaction rồi trả `cancelled`; không cần browser. Terminal cancel response và `invite.cancelled` event đều mang cùng `release_reason`, Bot đưa cả hai qua cùng idempotent state handler; wallet credit vẫn có state guard nên không hoàn đôi.

Nếu invite đang `inviting/revoking` có lease:

1. Service không tranh click bằng một worker khác.
2. set `order_reservations.cancel_requested=1`, trả `202 {cancel_pending:true}`.
3. worker hiện tại/recovery reconcile side-effect.
4. nếu Members -> `joined`, emit joined; refund bị từ chối.
5. nếu Pending -> revoke rồi verify.
6. nếu không có effect -> transaction set `order_reservation.hold_state='released'`, `released_at`, bump revision -> `cancelled`.
7. chỉ sau `invite.cancelled` xác nhận reservation released Bot mới cộng ví.

Nếu service down -> giữ `refund_pending` + reservation; không cộng ví trước.

Refund Bot trong `BEGIN IMMEDIATE`:

- state guard.
- wallet credit.
- `transactions(type='refund')`.
- orders -> refunded.
- sold adjustment theo policy hiện tại.
- notification/audit.

### 7.18 Stock cache Bot và accepted shadow

Chỉ `primary` chạy `_canva_stock_loop` mỗi ~60s.

Cache mỗi pool:

```text
stock_cache:<pool>
stock_at:<pool>       # as_of từ Service, freshness
stock_revision:<pool> # revision cùng DB snapshot, correctness
```

`CANVA_STOCK_STALE_SECONDS` vẫn có thể là 180s cho **kết nối Bot -> Service**: nếu Bot không lấy được snapshot Service mới quá ngưỡng này, fail closed `service_stock=0`.

**Cache revision phải đơn điệu:** Bot chỉ ghi đè `stock_cache/stock_at/stock_revision` khi response có `inventory_revision > current_revision`, hoặc revision bằng nhau nhưng `as_of` không cũ hơn. Response có revision thấp hơn bị bỏ qua. Luật này tránh UI stock nhảy lùi; shadow correctness vẫn là lớp bảo vệ cuối.

Khi nhận `inventory.changed`, primary đánh dấu pool cache `dirty` và trigger refresh ngay; nếu reason là emergency pause và refresh chưa xong, fail-closed tạm thời cho pool bị ảnh hưởng. Như vậy `ops_paused` không phải chờ chu kỳ poll tiếp theo mới ngừng bán.

Điều này khác với `CANVA_TEAM_STOCK_HARD_STALE_SECONDS` của snapshot browser từng Team.

`get_available_stock()` Canva:

```text
pool = product.canva_pool   # bắt buộc, không fallback default
service_stock, stock_at, stock_revision = fresh bot cache hoặc 0
pending_payment = pending theo pool
local_paid = holds_local_reservation(..., stock_revision) theo pool
return max(service_stock - pending_payment - local_paid, 0)
```

### 7.19 Background ownership trong repo hai bot profile

Repo hiện chạy `primary` và `secondary` dùng chung DB. v7 chốt:

**Chỉ primary chạy:**

- Canva web route `/internal/canva/events`.
- `_canva_submit_loop`.
- `_canva_pull_loop`.
- `_canva_notification_loop`.
- `_canva_stock_loop`.
- Canva reconciliation/sweeper phía Bot.

**Secondary vẫn được:**

- tạo order/payment transaction.
- tạo `canva_orders` reservation trong cùng transaction.
- nhận email/confirm callback từ user của bot phụ.
- đọc state chung DB.

Primary khi gửi notification dùng `orders.bot_profile` để chọn token bot phụ nếu cần.

Nếu primary down nhưng secondary còn sống: customer interaction có thể ghi DB, reservation vẫn giữ; submit/event/notification chờ primary sống lại. Không có hai loop tranh cursor/job.



`web_retry_delivery()`/dashboard retry có thể gọi `deliver_product(..., ctx=None)`. Nhánh Canva phải:

- hoạt động idempotent khi `ctx=None`;
- không phụ thuộc Telegram context để tạo/khôi phục state;
- enqueue message hỏi email/trạng thái qua `canva_notifications` thay vì send trực tiếp;
- notification worker `primary` chọn token theo `bot_profile`, nên order của `secondary` vẫn nhận tin đúng bot;
- dashboard hiển thị trạng thái thật (`awaiting_email`, `waiting_capacity`, `review_pending`, ...) thay vì câu chung "chờ admin giao thủ công".

## 8. State machine chuẩn

### 8.1 Bot

```text
pending_payment  --payment tx atomically--> awaiting_email (canva_orders exists, attempt=1, invite_round=0)
                                        ↓
                                   confirming
                                        ↓
                                   submitting(attempt=N)
                                        ↓ service accepted + accepted_revision
                                     accepted
                         ┌──────────────┴───────────────┐
                         ↓                              ↓
              invite.waiting_capacity              invite.sent
                         ↓                              ↓
                 waiting_capacity               invited(round=1..3)
                                                        ↓
                         ┌──────────────────────────────┼─────────────────────┐
                         ↓                              ↓                     ↓
                      joined                         expired              review_pending
               orders.delivered           Service hold continues   Service hold continues
                                                      ↓                     ↓
                                            reinvite/refund       auto-expire OR manual resolve

failed(reason=already_member|email_active, invite_round unchanged)
    -> awaiting_email -> attempt+1 on next confirmed email

refund_pending -> refunded OR joined/no-refund
```

`waiting_capacity` là display state; `order_reservation` Service là inventory authority. Sau first accept, mọi failed/expired/review state tiếp tục dùng cùng reservation; Bot chỉ giữ shadow cho tới stock revision đã quan sát accepted revision.

Refund pre-first-accept nhưng `first_submit_at!=NULL` tạo Service tombstone `released/cancelled_before_accept`; mọi delayed submit sau đó terminal `409 order_closed`. Không có đường `released -> held` trong cùng `order_code`.

### 8.2 Service

```text
attempt row queued
  ├─ wait_reason=waiting_capacity  (order_reservation held/unassigned)
  └─ claim lease -> inviting
                     ↓ fresh scan
          already Member before intent -> failed/already_member (NO invite_round)
          foreign Pending -> failed/email_active (NO invite_round)
          not present -> click_intent commit -> click
                     ├─ Pending verified -> assign next invite_round -> invited
                     ├─ Member during recovery with intent -> assign/recover invite_round -> joined
                     └─ no effect -> worker retry/waiting_capacity

invited
  ├─ Member -> joined + reservation fulfilled
  ├─ Pending disappears twice -> vanished -> 2 full reconciles
  │      ├─ no unexplained member delta -> expired + reservation held/unassigned
  │      └─ unexplained member delta -> possible_unmatched_join/manual review
  └─ TTL -> revoking

revoking
  ├─ Member -> joined
  └─ Pending gone -> expired + reservation held/unassigned

cancel_requested can overlay queued/inviting/invited/revoking/vanished:
  reconcile -> cancelled(reservation released) OR joined(reservation fulfilled)

joined -> later physically removed -> closed
```

### 8.3 Reservation state invariant

Mỗi paid entitlement ở mọi thời điểm phải thuộc ít nhất một trong:

```text
pending order hold
Bot local/shadow hold (chỉ pre-first-accept + shadow)
Service order_reservation held: assigned synthetic / physical Pending / unassigned pool hold
Service physical Member + reservation fulfilled
terminal delivered/refunded
```

Chỉ có **một** cross-service ownership handoff: first Service accept. Sau đó state/event không hand entitlement về Bot. Transition nội bộ Service giữa synthetic/physical/unassigned phải atomic hoặc overlap bảo thủ; không có transition được phép tạo khoảng trống.

## 9. Ma trận lỗi

| Sự cố | Hành vi | Phục hồi |
|---|---|---|
| Hai process cùng tạo pending order slot cuối | `BEGIN IMMEDIATE` + re-check, chỉ một insert thắng | process còn lại báo hết hàng |
| Payment đổi pending -> paid | local `canva_orders` tạo trong cùng transaction | không có stock gap |
| Wallet mua slot cuối song song | re-check + debit + paid reservation cùng transaction | không oversell |
| Service tắt trước khi bán | Bot cache stale >180s -> 0 | service sống -> mở bán lại |
| Service accept nhưng Bot cache còn ảnh cũ | accepted shadow hold tới khi `stock_revision >= accepted_revision` | không có B1/snapshot race |
| HTTP 202 mất sau Service commit | Bot submitting + retry idempotent | lấy cùng `accepted_revision` |
| Email đã là member trước order | `already_member`, attempt kết thúc nhưng `invite_round` không tăng; existing Service reservation không release | khách đổi email với `attempt+1` |
| Chromium chết trước click | intent/lease reconcile | retry an toàn |
| Chromium chết sau click trước DB commit | Pending/Members + `click_intent_at` reconcile | không blind double invite |
| Capacity mất sau accepted | `waiting_capacity`, backlog trừ khỏi `/stock` | scheduler FIFO ưu tiên backlog; submit mới không được ăn phần capacity reserve; >2h refund protocol |
| Invite expired chờ khách chọn | Service reservation giữ `held`, chuyển unassigned `expired_choice` | event tới Bot chậm vẫn không bán mất entitlement |
| Pending biến mất bất thường | `vanished -> review_pending`; 2 full reconcile | không member delta -> auto expired; có unexplained delta -> manual review, no auto-refund |
| Event `expired/failed` tới Bot chậm | Service `order_reservation` vẫn held | `/stock` không tăng do event latency; không có handback gap |
| POST `/invites` timeout rồi Bot refund | Bot set `refund_pending` trước; `/cancel` tạo/resolve reservation hoặc tombstone | delayed POST sau tombstone -> `409 order_closed`; không vừa refund vừa invite |
| Khách bỏ dở khi `awaiting_email` sau accept | persisted `hold_deadline_at` | hết hạn -> cancel/refund protocol; không giữ slot vô hạn |
| Round limit đã hết | admission + pre-click barrier chặn trước `click_intent_at` | side-effect không được tạo; nếu impossible violation vẫn persist+revoke+alert |
| `/cancel` tới khi Invite lease đang chạy | set `cancel_requested`, không tranh worker | current/recovery reconcile rồi cancel/join |
| Chromium chết sau Revoke | stale revoking reconcile | không kẹt |
| Bot primary tắt, secondary sống | secondary vẫn ghi reservation/input; no background loops | primary sống lại xử lý backlog |
| Webhook out-of-order | không advance pull cursor | contiguous pull lấp gap |
| Events tăng dài | Bot ack contiguous seq; retention purge | không xoá event chưa ack |
| Telegram send crash gap | có thể gửi lặp hiếm | at-least-once, no duplicate intent |
| Sheets cookie DB tự rotate | so `sheet_cookie_hash`, không `cookie_hash` | không import ngược cookie cũ |
| Sheets lỗi | core invite/refund dùng DB | alert/backoff |
| Cần dừng Team ngay khi Sheets lỗi/chậm | Admin UI set `ops_paused=1`; bump revision + `inventory.changed` | Service admission dừng ngay; Bot primary fail-closed/refresh pool ngay, audit; không sync Sheet |
| Canva UI đổi/captcha | Team rời stock + alert | manual mode/import/session fix |
| Admin giảm capacity ngoài hệ thống sau sale | fresh scan chặn click vượt ghế | waiting_capacity/refund SLA |

## 10. Admin UI

### 10.1 Sessions

- label.
- owner email/name.
- health/session status.
- last check.
- import session write-only.
- test session.
- revoke local stored session.
- list Teams discovered dưới session.

### 10.2 Teams

- Team ID.
- Team name.
- plan.
- pool (**read-only ở UI v1; sửa trên Sheet**).
- capacity detected / override (**override read-only ở UI v1; sửa trên Sheet**).
- Members.
- Pending.
- synthetic hold + unassigned backlog liên quan.
- free/capacity.
- enabled/sheet_enabled (**read-only ở UI v1; sửa trên Sheet**).
- **ops_paused** emergency toggle (UI ghi trực tiếp DB runtime flag, không sync Sheet), kèm "Pause tất cả Team của session".
- health.
- sync now.

### 10.3 Invites

- order code.
- email masked mặc định.
- attempt.
- invite_round (0/NULL trước send, bình thường 1..3; >3 chỉ anomaly evidence cần revoke/alert).
- Team.
- status.
- lease/worker status.
- timestamps.
- order_reservation state/reason (held/fulfilled/released; waiting/expired/review).
- review reason / possible_unmatched_join / review SLA countdown.
- manual reconcile.
- manual resolve: joined / not-joined-safe.
- manual revoke.
- screenshot lỗi.
- audit trail.

Manual action phải ghi audit. Không cho UI sửa thẳng DB status nếu không qua state transition/reconcile.

### 10.4 Bot dashboard

Chỉ hiển thị:

- service health.
- worker health.
- stock theo pool.
- số `canva_orders` theo state.
- số notification pending.
- link Admin UI.

Bot dashboard không hiển thị cookie.

---

## 11. Deploy & Docker

### 11.1 Repo riêng

```text
VietHa-PremiumShop/
  docker-compose.yml
  ...

vhps-canva-service/
  app/
  worker/
  sheets/
  admin_ui/
  tools/
  tests/
  Dockerfile
  docker-compose.yml
```

**Không thêm `canva-service:` vào compose Bot** nếu đã quyết định repo/compose riêng.

Compose Bot chỉ tham gia external network `canva-net`.

Compose Service tham gia:

- `canva-net` cho API/webhook nội bộ.
- default egress network để truy cập canva.com/Google Sheets API.
- `proxy` chỉ cho Admin UI qua Caddy.

### 11.2 Tạo network

Nếu muốn internal network đúng nghĩa:

```bash
docker network create --internal canva-net
```

Nhưng container service vẫn cần egress Internet, nên service phải đồng thời gắn một network non-internal khác.

Bot/service dùng DNS container/service name trên `canva-net`.

### 11.3 Ports

- `8080`: Internal API, expose trong Docker network, không publish host/Caddy.
- `8081`: Admin UI, route qua Caddy TLS.

### 11.4 Resource

- Playwright image chính thức phù hợp version.
- non-root user.
- `shm_size` phù hợp.
- memory limit.
- `restart: unless-stopped`.
- browser concurrency thấp ở v1.
- monitor `docker stats` tuần đầu.

### 11.5 Env service

```text
CANVA_API_SECRET
CANVA_EVENT_SECRET
CANVA_SECRET_KEY
BOT_INTERNAL_URL
CANVA_INVITE_TTL_MINUTES=30
CANVA_SCAN_SECONDS=60
CANVA_MAX_WORKER_ATTEMPTS=3
CANVA_MAX_EMAIL_ATTEMPTS=5
CANVA_EMAIL_REENTRY_HOURS=24
CANVA_OPERATION_LEASE_SECONDS=180
CANVA_NO_SLOT_REFUND_HOURS=2
CANVA_REVIEW_SLA_HOURS=12
CANVA_REVIEW_REMINDER_HOURS=2
CANVA_STRATEGY=fill
CANVA_HEADLESS=1
CANVA_BROWSER_CONCURRENCY=1
CANVA_TEAM_REFRESH_TARGET_SECONDS=1800
CANVA_TEAM_STOCK_HARD_STALE_SECONDS=21600
GOOGLE_SHEET_ID
GOOGLE_SA_KEY_FILE
SHEETS_POLL_SECONDS=60
SHEETS_COOKIE_MODE=keep
CANVA_PROXY=<optional>
CANVA_ADMIN_USER
CANVA_ADMIN_PASS_HASH
```

### 11.6 Env Bot

```text
CANVA_ENABLED=0|1
CANVA_API_URL=http://canva-service:8080/v1
CANVA_API_SECRET
CANVA_EVENT_SECRET
CANVA_STOCK_STALE_SECONDS=180
CANVA_SUBMIT_ALERT_MIN=15
CANVA_SUBMIT_REFUND_HOURS=2
CANVA_NO_SLOT_REFUND_HOURS=2
```

### 11.7 Backup

- backup SQLite service bằng cơ chế an toàn với WAL.
- backup Bot DB như hiện tại.
- giữ `CANVA_SECRET_KEY` tách khỏi backup DB nhưng có quy trình restore.
- screenshots không backup mặc định.
- Sheets cookie `keep` chỉ là recovery phụ, không thay DB backup.

---

## 12. Security

### 12.1 Cookie

Cookie/session tương đương quyền account Canva.

DB service:

- encrypted at rest bằng `CANVA_SECRET_KEY`.
- không log.
- không event.
- không API response.
- Admin UI write-only.

Google Sheets với `keep`:

- plaintext.
- version history có thể giữ bản cũ.
- chỉ owner + service account.
- không link sharing.
- owner Google bật 2FA/security key nếu có.
- audit share định kỳ.

Nếu sau này đổi `keep_encrypted` hoặc `scrub`, schema/service không phải đổi lớn.

### 12.2 Email

Plan **không tuyên bố không lưu email**.

Email được lưu vì cần:

- owner account.
- customer invite target.
- Members/Pending reconcile.

Giảm thiểu:

- mask log.
- API chỉ trả email khi nghiệp vụ thật sự cần.
- UI mask mặc định.
- snapshot Members/Pending có thể mã hoá hoặc hash nếu chỉ cần membership lookup.

### 12.3 Login boundary

Nếu session hết hạn, hệ thống dừng. Không tự login Canva/Google. Không nhập password/OTP/TOTP.

---

## 13. Testing

Mỗi correctness issue từ các vòng review Opus và các blocker phát hiện khi đối chiếu repo phải có regression test riêng.

### 13.1 Service unit/state tests

- 2 claimers tranh slot cuối.
- physical Pending + synthetic hold không double-count.
- one `order_reservation` per order; subsequent attempts/reinvites không tạo hold thứ hai.
- unassigned entitlement hold trừ pool stock và chuyển atomically sang assigned synthetic hold.
- active email unique theo `(pool,email)`, nhưng email có thể độc lập ở pool khác nếu business rule cho phép.
- một order tối đa một active attempt; submit email mới khi attempt cũ active -> `409 order_busy`.
- joined email same pool -> `already_member`; `closed` giải phóng.
- join detection update Members snapshot + reservation fulfilled atomically; không có synthetic/physical gap.
- fresh-scan thấy Member **không có click_intent** -> không joined order mới.
- stale inviting: Member + click_intent -> joined; Pending + intent -> invited; none -> retry.
- stale revoking 3 nhánh Members/Pending/none.
- capacity mất sau accepted -> reservation held/waiting_capacity, không failed/release.
- backlog được ưu tiên trước `/stock` new sale.
- **N2 admission:** raw_free=1 + backlog=1 + submit mới -> submit nhận 409 no_slot; backlog được assign trước.
- raw_free=2 + backlog=1 -> tối đa 1 capacity có thể nhận submit mới; backlog reservation không bị xâm phạm.
- `cancel_requested` trong lúc lease -> reconcile rồi cancelled/joined.
- Pending biến mất 1 lần -> chưa vanished; 2 fresh scans -> vanished.
- revoke -> expired: physical Pending biến mất nhưng order_reservation chuyển held/unassigned trong cùng transaction; `/stock` không tăng dù Bot chưa nhận event.
- vanished + 2 full reconcile không unexplained member delta -> auto expired.
- vanished + unexplained member delta -> possible_unmatched_join, chặn auto-refund, admin reminder SLA.
- owner/baseline/allowlist/joined member không bị báo unknown.
- `attempt` khác `invite_round`: already_member/email_active không tăng round; network retry không tăng attempt; email mới tăng attempt.
- browser-level already_member/email_active sau first accept: attempt fail nhưng order_reservation held -> awaiting_email, stock không tăng trước Bot event.
- `invite_round` chỉ gán khi Pending/Member recovery xác nhận send; crash/retry không gán hai round.
- first_invited_at round 2/3 không reset.
- TTL race joined đúng lúc expiry.
- member removed -> closed.

### 13.2 Fake Canva stateful

Fake UI/app hỗ trợ:

```text
Invite -> Pending
Join -> Members
Revoke -> Pending gone
external admin member add/remove
manual pending cancel
login redirect
Google redirect
captcha
UI delayed consistency
browser crash hooks before/after click
```

Playwright thật chạy trên fake app.

### 13.3 P0/manual Canva behavior tests

- Web UI email invite có thực sự chỉ accept bằng đúng invited email, đối chiếu docs hiện tại.
- Invite link khi đang login account email khác.
- Daily/per-Team invite rate/cooldown/anti-abuse limit.
- People scan latency p50/p95 để tính team budget concurrency 1.
- Session capture máy A -> VPS/IP khác.
- Team stable ID, capacity location, pagination Members/Pending.
- Kiểm tra có Admin API menu/client trên account mục tiêu; nếu có eligibility Enterprise/District/Campus thì dừng để review API-first path.
- Ghi nhận Canva native invitation có thể có TTL riêng dài hơn (docs hiện nêu 30 ngày); plan shop vẫn chủ động revoke ở 30 phút, không nhầm hai mốc khi quan sát Pending.

### 13.4 Session/Sheets tests

- parse 4 cookie format, filter domain, encrypt/decrypt.
- `cookie_hash` rotate trong DB không trigger re-import Sheet.
- chỉ Sheet cookie content đổi so với `sheet_cookie_hash` mới import.
- Sheet là writer duy nhất cho Pool/Bật/Override ở v1.
- UI không sửa các cột đó.
- `ops_paused` UI toggle không sync Sheet; sellable = sheet_enabled AND NOT ops_paused; audit đầy đủ.
- ops pause transaction bump inventory revision + emit inventory.changed; Bot primary invalidates/refreshes cache ngay; emergency path fail-closed khi chưa refresh.
- baseline snapshot lúc enable + Allowlist sync dùng đúng cho anomaly reconcile.
- blank cookie không xoá DB.
- batch changed cells, 429/backoff.
- `keep|keep_encrypted|scrub` nếu vẫn giữ 3 mode.
- restore account/team từ Sheet.

### 13.5 Bot stock/payment tests

**Blocker atomic reservation:**

1. pending payment creation: 2 process/thread tranh slot cuối -> chỉ một pending order được tạo.
2. `mark_pending_order_paid`: pending hold biến mất và paid `canva_orders` xuất hiện trong cùng transaction.
3. MB claim/Binance/BEP20: cùng invariant như trên.
4. wallet: available re-check + debit + paid order + canva reservation atomic.
5. crash sau payment commit trước `deliver_product()` -> reservation vẫn tồn tại.

**B1 accepted shadow:**

```text
stock revision=100, available=1
A accepted -> accepted_revision=101
cache revision vẫn 100
=> available phải 0
fresh stock revision>=101 phản ánh A
=> shadow bỏ nhưng available vẫn đúng
stock request bắt đầu trước commit nhưng response đến sau vẫn revision=100 -> không được bỏ shadow
```

- Service 202 mất -> retry lấy cùng accepted_revision.
- **Service->Bot handback gap regression:** expired/failed event bị delay nhưng Service reservation held => pool stock không tăng; không bán entitlement cho order khác.
- explicit cancel releases reservation trước refund; sau release stock có thể tăng dù wallet refund đang retry, vì slot entitlement đã chuyển thành money claim.
- `stock_at` dùng Service `as_of` cho freshness, không Bot receive time.
- stock/accept race dùng revision; không dựa timestamp ordering.
- cache response revision thấp hơn current bị bỏ; equal revision chỉ nhận nếu as_of không cũ hơn.
- expired còn reinvite right -> Service order_reservation held; local Bot shadow chỉ pre-handoff.
- failed/review_pending sau Service accept giữ entitlement bằng order_reservation; trước Service accept mới dùng Bot local hold.
- accepted browser-level `already_member/email_active` -> **không release order_reservation**; attempt fail, Bot về awaiting_email, attempt+1 ở email mới, invite_round không đổi.
- max email attempts -> support/admin, không silently drop reservation.
- pending/local tính theo pool, hai product cùng pool không độc lập.
- Canva product thiếu pool -> validation error, không fallback.

### 13.6 Bot process ownership tests

- primary chạy đúng 1 submit/pull/notify/stock loop.
- secondary không start các loop/webhook route.
- secondary vẫn tạo paid reservation và nhận email state.
- primary gửi notification đúng secondary token bằng `bot_profile`.
- `web_retry_delivery(ctx=None)` Canva idempotent; hỏi email/trạng thái qua notification outbox, không cần ctx.
- primary down -> secondary reservation không mất.

### 13.7 Event/HMAC tests

- webhook seq 1042 trước 1041 không advance pull cursor.
- pull contiguous + dedupe rồi advance.
- ack seq chỉ tăng contiguous; purge không xoá >ack.
- HMAC query order canonicalization.
- `inventory.changed` webhook/pull -> pool cache dirty/immediate refresh; out-of-order revision không ghi lùi cache.
- Sheet Bật/Pool/override change -> revision bump + inventory.changed cho mọi pool bị ảnh hưởng.
- thay query nhưng reuse signature -> reject.
- nonce/skew/body limit.

### 13.8 Refund/reinvite race tests

- **R1 delayed-submit tombstone:** giữ `POST /invites` chưa xử lý -> Bot timeout, atomically `refund_pending` -> `/cancel` commit tombstone -> delayed POST xử lý sau phải `409 order_closed`; không tạo reservation held/attempt/click.
- `/cancel` unknown order lặp nhiều lần -> cùng tombstone/idempotent cancelled; GET trả `hold_state=released + release_reason=cancelled_before_accept`.
- `first_submit_at` phải được persist trước network call; nếu field khác NULL thì test cấm direct refund kể cả GET not-found.
- submit worker không claim `refund_pending`; cancel và submit cùng lúc serialize thành một trong hai kết quả an toàn: tombstone-before-accept hoặc held-then-cleanup.
- response `202` đến sau khi Bot đã `refund_pending` không được transition ngược thành `accepted`; handler tiếp tục cancel path.
- **R3 round barrier:** khi `MAX(invite_round)=3`, `/reinvite`/new attempt bị từ chối trước queue/click; pre-click transaction cũng chặn và không set `click_intent_at`.
- impossible post-click round-limit violation -> vẫn persist physical invite + policy_violation + admin.alert + TTL/revoke; không bỏ orphan Pending.
- **R4 hold deadlines:** từng hold reason trong §7.16b được test với fake clock; restart không reset deadline.
- awaiting_email sau accepted quá hạn -> refund_pending -> cancel -> released -> refund.
- max email attempts/review suspicious hết SLA -> reminder, **không** auto-refund.
- refund double-click 2 device -> một wallet credit.
- reinvite và refund đồng thời -> một state transition thắng.
- `/cancel` khi inviting lease -> 202 pending, không refund trước `order_reservation` released + cancelled event.
- service reconcile thành joined trong lúc cancel -> refund bị chặn.
- vanished/review_pending -> auto-refund bị chặn khi có possible_unmatched_join; no-delta path auto-expired sau 2 reconcile.
- review SLA reminder không tự refund suspicious case.

### 13.9 Dashboard/regression tests

- `category_available_map()` vẫn tô sold-out đúng cho Canva.
- hai product cùng pool không được coi là hai kho độc lập.
- dashboard tổng Canva hiển thị **theo distinct pool**, không cộng `products.stock` của từng product Canva.
- `sync_product_stock()` nếu vẫn ghi stock cho Canva chỉ là display cache; aggregate dashboard không sum các row cùng pool.
- key/dropship regression giữ nguyên.

### 13.10 Contract + chaos

Contract:

- schema gồm `order_reservation(hold_state,hold_reason,release_reason,hold_deadline_at)`, cancel tombstone, `/cancel {pool}`, `order_closed`, `attempt`, `candidate_round`, `invite_round`, `already_member`, `email_active`, `order_busy`, `reinvite_limit`, `invite.vanished`, `invite.waiting_capacity`, `inventory.changed`, `wait_reason`, `cancel_pending`, nullable `service_accepted_at/accepted_revision` cho tombstone, `stock.as_of`, `stock.inventory_revision`.
- HMAC canonical target.

Chaos kill:

1. payment commit trước `deliver_product()`.
2. Service first-accept/queued commit trước HTTP 202.
3. Service expire/revoke commit rồi delay/drop event 10 phút: order_reservation vẫn giữ pool slot.
4. Browser pre-send failure commit rồi delay event: reservation vẫn giữ.
5. Cancel release commit rồi Bot refund worker crash: không double entitlement; refund retry idempotent.
6. Chromium before click intent / after intent / after click.
7. capacity external shrink giữa accept và click.
8. revoke after click before DB commit.
9. cancel request trong active lease.
10. bot event commit before webhook response.
11. Telegram send before mark sent.
12. primary bot down, secondary still accepting user messages.
13. network cut 10m, Sheets offline/429.
14. delayed first POST `/invites` nằm sau timeout; `/cancel` tombstone commit trước khi POST xử lý.
15. restart Bot/Service trong mọi hold deadline; deadline không reset.

Acceptance của chaos: không mất tiền/order, không physical double-invite do blind retry, không double refund, reservation conservation luôn giữ.

## 14. Rủi ro

0. **Có API chính thức nhưng không phải plan nào cũng dùng được.** Canva Admin API hiện chỉ khả dụng cho Enterprise, District, Campus ở Organization Admin. Nếu target account đủ điều kiện mà vẫn chọn browser automation thì đó là quyết định cần giải thích riêng; P0 phải gate trước.

1. **Canva UI automation dễ vỡ**: selector thay đổi, challenge, captcha. Có manual fallback + alert + fake UI tests.
2. **Canva/Google có thể invalidate session**: account tự ra khỏi stock, admin import lại.
3. **Session phụ thuộc IP/device** chưa xác minh: P0 phải test từ máy capture sang VPS.
4. **ToS / resale risk**: automation và bán slot có thể vi phạm điều khoản Canva. Đây là rủi ro kinh doanh ngoài khả năng code loại bỏ.
5. **Cookie plaintext trên Sheets** là credential exposure lớn nhất. `keep` là quyết định vận hành có chủ ý.
6. **Capacity UI có thể không đọc được**: admin override bắt buộc trước khi Team được `enabled` nếu capacity không đáng tin.
7. **Stable Team ID có thể khó lấy**: phải khảo sát P0. Fallback name chỉ là giải pháp tạm thời.
8. **Physical state có eventual consistency**: sau click Invite/Revoke cần confirm/retry và không kết luận từ một snapshot duy nhất.
9. **Hai DB**: Service quyết định physical invite/team; Bot quyết định tiền. Reconcile/report định kỳ cần tồn tại.
10. **Telegram exactly-once không khả thi**: dùng durable intent + dedupe, chấp nhận khe crash sau external send.
11. **Nhiều Team dưới một account**: cần per-account lock để thao tác UI không tranh session/context.

---


- **Residual click-intent ambiguity:** nếu worker đã commit `click_intent_at` nhưng crash **trước** click, đúng lúc admin tự thêm chính email đó bằng tay, recovery có thể quy membership cho order và đánh `joined`. Đây là race cực hiếm, không thể phân biệt hoàn hảo từ UI state; giảm thiểu bằng audit timestamp/manual-add policy và chấp nhận như residual risk.
- **Race tồn kho sản phẩm key thường ngoài phạm vi:** repo hiện cũng check stock ngoài transaction ở một số đường key thường. v7 chỉ sửa atomic reservation cho `delivery_type='canva_invite'` để không đổi behavior hiện hữu của key/dropship. Nên mở issue riêng nếu muốn harden inventory chung sau này.

## 15. P0 cần kiểm chứng trước khi chốt selector/schema cuối

1. **Admin API eligibility:** account mục tiêu có phải Enterprise/District/Campus Organization Admin và tạo được Admin API client không? Nếu có, review lại API-first trước P1.
2. Stable Team/Workspace ID có lấy được đáng tin không.
3. Canva hiển thị capacity ở đâu, pagination Members/Pending ra sao.
4. `People` scan latency p50/p95 trên VPS để tính team budget concurrency 1.
5. Cookie capture máy A dùng trên VPS/IP khác có bị challenge không.
6. Invite/revoke UI cụ thể, selector role/text và eventual consistency.
7. **Email-bound behavior:** lời mời bằng email có reject khi link mở trong account Canva email khác đúng như docs không.
8. Canva có cooldown/rate limit số invite theo Team/account/ngày không; nếu chạm limit thì health/wait reason nào.
9. Pending bị admin hủy tay thể hiện thế nào trong UI.
10. Team/account có plan Business nào không expose đủ member list/capacity để stock model hoạt động không.
11. Đo cookie cell length thực tế nếu giữ Sheets mode `keep`.
12. Kiểm tra `category_available_map()/dashboard` thực tế chỉ cần boolean hay có hiển thị số tổng, để chọn cách dedupe pool nhỏ nhất.

## 16. Quyết định đã chốt

- Service repo/container/DB riêng, Bot giữ money domain.
- `deliver_product()` branch trước `_autobuy_refill()`.
- Reservation correctness bắt đầu **trong transaction payment/order creation**, không đợi delivery function.
- Pool là inventory domain; Canva product bắt buộc có `canva_pool`.
- B1 fix bằng **monotonic inventory revision**: `accepted_revision` vs `/stock.inventory_revision`; timestamp chỉ audit/freshness. Response 202 stock snapshot là tối ưu thêm.
- Email already-member không được biến order mới thành joined; thêm `click_intent_at` write-ahead.
- `attempt` tách khỏi `invite_round`; rejected email trước send không tốn lượt mời lại.
- Trước first Service accept, Bot local hold giữ entitlement; sau first accept, Service `order_reservation` giữ entitlement xuyên expired/failed/review.
- Service `order_reservation` giữ entitlement xuyên suốt sau first accept; unassigned held reservations trừ `/stock` và admission, scheduler FIFO ưu tiên reservation cũ.
- `vanished` là anomaly state: 2 full reconcile không delta -> attempt expired nhưng reservation vẫn held; unexplained delta -> manual review + no auto-refund + SLA reminder.
- Background Canva phía Bot chỉ chạy primary.
- Sheet là writer duy nhất cho Pool/Bật/Capacity override ở v1; Admin UI read-only các field này. `ops_paused` là emergency runtime override riêng của UI, không sync Sheet.
- `sheet_cookie_hash` tách khỏi rotated storage-state hash.
- HMAC ký canonical path + query.
- Event contract gồm `invite.vanished` + `invite.waiting_capacity` + `inventory.changed` + normalized failure reasons; retention dựa contiguous ack seq.
- `/cancel` dùng `cancel_requested`, không tranh active lease.
- Email normalize chỉ lower+strip, không Gmail alias normalization.
- Browser Team refresh target 30m, hard stale 6h mặc định, fresh-scan trước side-effect. Bot stock cache chỉ tiến theo monotonic revision.
- Canva Admin API là P0 gate: nếu eligible thì ưu tiên API và review lại trước browser implementation.
- `SHEETS_COOKIE_MODE=keep` vẫn là quyết định hiện tại, với rủi ro plaintext đã ghi rõ.
- Hoàn tiền tự động về ví Bot; bank/USDT refund thủ công.

## 17. Lộ trình v7

Ước lượng tăng so với v3 vì bổ sung crash recovery, pool, Team identity và notification/event correctness.

| Giai đoạn | Nội dung | Ước lượng |
|---|---|---:|
| **P0 - Khảo sát + API gate** | Admin API eligibility; Team ID/capacity; email-bound behavior; IP/session portability; selector; scan latency; invite limits | 2-3 ngày |
| **P1 - Contract + skeleton** | repo, compose, API schema, event schema, HMAC, fake services | 2-3 ngày |
| **P2 - Service core** | DB account/team/invite, stock model, leases, scheduler, reconcile engine, event outbox, Admin UI nền | 5-7 ngày |
| **P3 - Bot integration** | delivery branch trước autobuy, atomic reservation trên mọi payment path Canva, email/attempt flow, submit loop, event/pull, notification outbox, refund, stock, dashboard retry ctx=None | **6-8 ngày** |
| **P4 - Session + Sheets** | import 4 formats, encryption, Sessions/Teams sync, pool/override, restore behavior | 3-5 ngày |
| **P5 - Browser worker** | Playwright, Team discovery, invite/revoke/join scan, lease recovery, supervisor | 5-8 ngày |
| **P6 - Contract/chaos/manual** | fake Canva state app, chaos matrix, runbook, regression | 3-5 ngày |
| **P7 - Rollout** | 1 Team / 1 product, quan sát ít nhất 1 tuần trước mở rộng | theo thực tế |

Tổng engineering trước rollout: khoảng **26-39 ngày công** nếu làm cẩn thận một người. Có thể song song P2/P3 sau khi P1 contract ổn định.

### MVP chia lớp rủi ro

Sau P3 có thể chạy **manual mode**:

```text
Bot giữ tiền/reservation/email
Service quản lý state/Team/event
Admin bấm Invite/Revoke thủ công trong UI
```

P5 mới thay thao tác người bằng Playwright. Cách này giúp logic tiền + stock được kiểm chứng trước khi đưa browser automation vào.

---

## 18. Tiêu chí nghiệm thu

### Isolation

- Tắt Canva Service -> Bot vẫn bán/phục vụ sản phẩm khác bình thường.
- **Bot cache từ Canva Service** stale -> 0 trong <= 3 phút; Team browser snapshot dùng refresh/hard-stale riêng.

### Inventory

- Khách vừa paid dù chưa nhập email cũng giữ một slot logic.
- Pending payment và paid reservation đều được tính theo `canva_pool`; hai sản phẩm cùng pool không được xem như hai kho độc lập.
- Tạo pending order slot cuối là atomic giữa primary/secondary; không tạo hai pending reservation cùng capacity.
- Payment `pending -> paid` không có khe reservation bằng 0; crash trước `deliver_product()` vẫn giữ slot.
- `accepted` không bỏ shadow hold cho tới khi Service `stock.inventory_revision >= accepted_revision`.
- Sau first accept, Service `order_reservation` giữ entitlement xuyên mọi expired/failed/review state; event latency không làm `/stock` tăng sai.
- `already_member/email_active` trước `invite.sent` không tăng `invite_round`; email mới dùng `attempt+1`.
- Mọi unassigned held `order_reservation` được trừ trước `/stock` và admission order mới; FIFO reservation cũ không bị vượt mặt.
- Không thể có 2 order paid hợp lệ tranh cùng slot cuối mà cả hai đều được hứa hàng.
- Physical Pending không bị trừ hai lần với `invited` DB.
- 2 worker tranh Team slot cuối -> chỉ 1 claim thành công.
- Email đã là member trước click-intent không thể làm order mới thành delivered; phải trả already_member/đổi email.
- Một order không thể có hai active attempts; `order_busy` chặn submit song song.

### Crash safety

- Kill Chromium sau click Invite trước DB commit -> restart không bấm Invite mù lần hai; reconcile ra Pending/Member đúng.
- Kill Chromium sau click Revoke -> restart xác định đúng `expired/joined/pending`.
- Không có record kẹt `inviting/revoking` vô thời hạn nếu worker sống lại.

### Event

- Contract có `invite.vanished`, `invite.waiting_capacity`, `inventory.changed`, `attempt`, `invite_round`, failure reason enum.

- Webhook out-of-order không làm mất seq.
- Bot tắt rồi bật lại -> pull nhận đủ event còn thiếu.
- Một `event_id` chỉ tạo một notification intent.

### Money

- `expired`/`failed` không đủ để refund; sau Service accept chỉ `cancelled` với `order_reservation=released` mới mở wallet refund.

- Refund idempotent.
- Không refund nếu đã `joined`.
- Không refund trước khi service xác nhận cancel khi order có thể đã được submit.
- wallet / transactions / order status khớp.
- Reinvite và Refund bấm đồng thời chỉ một transition thắng.
- Cancel trong active browser lease không refund trước reconcile terminal.
- Đơn có `first_submit_at!=NULL` không direct refund; `/cancel` unknown-order tạo tombstone và delayed submit không thể resurrect.
- Giới hạn 3 invite rounds được chặn trước click; nếu physical side-effect bất khả thi đã xảy ra thì hệ thống vẫn ghi nhận/revoke thay vì che giấu.
- Mọi non-suspicious hold có deadline tự kết thúc; suspicious review có SLA/reminder + manual resolution, không giữ im lặng vô hạn.

### Session & security

- Không password/TOTP/OTP credential trong DB/code/log.
- Service không tự login Canva/Google.
- Cookie không xuất hiện ở Bot, log, event, screenshot, API response.
- Ngoại lệ đã chấp nhận: cookie plaintext tồn tại trên Google Sheets do `SHEETS_COOKIE_MODE=keep`.

### Team model

- Team sellable iff `sheet_enabled=1 AND ops_paused=0`; emergency pause bump revision + `inventory.changed`, Bot fail-closed/refresh ngay dù Sheets lỗi.
- Vanished no-delta tự kết thúc; suspicious delta có baseline/allowlist + review SLA.

- Một owner/session có nhiều Team không ghi đè nhau.
- Reimport session update đúng Teams.
- Team disabled/health lỗi lập tức ra khỏi stock.
- Member bị gỡ sau `joined` -> membership `closed`, physical capacity được cập nhật.

### User flow

- Invite Pending confirmed -> khách được báo trong <= 2 phút.
- Join -> Bot báo thành công trong <= 2 phút.
- TTL 30 phút -> revoke + event trong <= 2 phút sau mốc, trừ trường hợp Canva/service đang unavailable.
- Service down qua TTL -> khi sống lại reconcile rồi revoke/join đúng, không áp dụng thao tác mù.

### Regression

- Key products và dropship giữ hành vi cũ.
- `_autobuy_refill()` không bao giờ chạy cho `delivery_type='canva_invite'`.
- Bộ test hiện có của repo vẫn pass.

---

## 19. Checklist trước khi bắt đầu code

### P0 gate
- [ ] Xác nhận Admin API eligible hay không trên account thật.
- [ ] Xác nhận email-bound accept trên web UI.
- [ ] Đo People scan p50/p95 + team budget.
- [ ] Kiểm tra invite cooldown/daily limit.
- [ ] Chốt stable Team ID/capacity/pagination.

### Contract/inventory
- [ ] `canva_pool` bắt buộc với Canva product, không fallback.
- [ ] Payment/order transition reservation atomic trong Bot DB.
- [ ] Pending creation re-check trong `BEGIN IMMEDIATE`.
- [ ] `accepted_revision` + `stock.inventory_revision` shadow rule; timestamp không làm correctness.
- [ ] `order_reservations` one-per-order; first accept là cross-service handoff duy nhất.
- [ ] Service unassigned entitlement formula **và admission order mới dùng cùng formula**; FIFO assign held reservation.
- [ ] `holds_local_reservation()` chỉ pre-first-accept + accepted shadow; post-accept entitlement luôn do Service reservation giữ.
- [ ] `attempt` vs `invite_round` semantics + max email attempts + one-active-attempt/order (`order_busy`).
- [ ] click_intent + already_member/email_active semantics; pre-send reject không tốn round.
- [ ] waiting_capacity/awaiting_email/expired_choice/review_pending đều giữ Service reservation; SLA refund đi qua explicit cancel/release.
- [ ] vanished auto-resolution 2 reconcile + explained-member baseline + Allowlist + 12h review SLA.

### Messaging/event/security
- [ ] Primary-only background loops.
- [ ] canonical HMAC gồm query.
- [ ] contiguous pull cursor + ack retention.
- [ ] `order_reservations.cancel_requested` semantics; expired/failed không release, cancelled mới release.
- [ ] **R1 tombstone:** `first_submit_at` commit trước network; mọi submitted order refund qua `/cancel {pool}`; unknown cancel tạo released tombstone; delayed `/invites` -> `409 order_closed`.
- [ ] Submit response state guard: `202` muộn không được ghi đè `refund_pending`; chỉ kích hoạt/tiếp tục cancel.
- [ ] **R2 hold semantics:** pre-send failure chỉ release Team assignment/synthetic hold; Service `order_reservation` vẫn held.
- [ ] **R3 round policy:** admission + pre-click check `candidate_round<=3`; persist `candidate_round` trước click để recovery; post-side-effect violation vẫn persist/audit/revoke.
- [ ] **R4 hold deadline table:** persist deadline cho awaiting-email/waiting-capacity/expired-choice; review/max-attempt SLA + reminder.
- [ ] event contract có vanished/waiting_capacity/inventory.changed + normalized failure reason.
- [ ] notification outbox + `web_retry_delivery(ctx=None)` state-aware.
- [ ] `sheet_cookie_hash` tách rotated cookie hash.
- [ ] Sheet-only writer cho Pool/Bật/Override; UI `ops_paused` emergency flag độc lập.

### Tests trước code browser thật
- [ ] Regression test cho từng B/H/M correctness issue từ Opus.
- [ ] Test atomic payment reservation blocker phát hiện khi đối chiếu repo.
- [ ] Test dashboard distinct pool + monotonic stock revision cache.
- [ ] Chaos test side-effect + payment gap + **Service->Bot event-delay entitlement gap** + cancel race.
- [ ] L12: không hiện đổi email khi active attempt; `409 order_busy` có UX riêng.
- [ ] L13: GET invite/dashboard hiển thị `hold_state=released + release_reason`, kể cả tombstone.
- [ ] L14: P0 ghi rõ Canva native invite 30 ngày không liên quan TTL shop 30 phút.
- [ ] Existing key/dropship/payment tests vẫn pass.
- [ ] Ghi issue riêng cho stock race của key thường; **không** mở rộng scope v7 sang key inventory.

## 20. Tóm tắt thay đổi v6 -> v7 để Opus kiểm diff cuối

Opus vòng 3 xác nhận kiến trúc v6 và toàn bộ N1-N5/L6-L11 đã đạt; chỉ còn R1-R4. v7 áp dụng cả bốn điều kiện cuối và các ghi chú L12-L14.

### R1 - refund đua với delayed `/invites`: **ĐÃ SỬA**

- `first_submit_at` được commit **trước** network call đầu tiên và đóng vai trò durable `ever_submitted`.
- Direct refund chỉ khi `first_submit_at IS NULL`.
- Mọi order từng submit: Bot chuyển `refund_pending` trước, rồi `/cancel`.
- `/cancel {pool}` unknown order tạo `order_reservation` tombstone `released/cancelled_before_accept`.
- `/invites` nhìn thấy reservation `released` -> `409 order_closed`, tuyệt đối không resurrect.
- `202` đến muộn sau `refund_pending` không được đổi Bot state ngược thành `accepted`; cancel path thắng.
- Schema cho phép `service_accepted_at/accepted_revision=NULL` chỉ ở tombstone pre-accept.
- GET/dashboard trả `hold_state/release_reason` để đối soát tombstone.

### R2 - hold semantics mâu thuẫn: **ĐÃ SỬA**

Pre-send `already_member/email_active` chỉ release **Team assignment/synthetic hold**. `order_reservation` vẫn `held`, chuyển `team_id=NULL, hold_reason='awaiting_email'`; inventory authority không quay về Bot.

### R3 - round limit kiểm sau click: **ĐÃ SỬA**

- admission tính `candidate_round` và chặn `>3` trước queue side-effect;
- transaction ngay trước `click_intent_at` kiểm lại và persist `candidate_round`;
- sau physical side-effect, round limit chỉ là assertion. Nếu impossible violation xảy ra, vẫn persist invite thật + `policy_violation` + alert + TTL/revoke. Không bao giờ bỏ orphan Pending vì policy check.

### R4 - hold vô hạn: **ĐÃ SỬA**

Thêm §7.16b với deadline/resolve rule cho mọi hold:

- pre-first-invite awaiting email: 24h từ paid;
- post-accept awaiting email: 24h từ failure nhưng không vượt reinvite window nếu đã có round 1;
- waiting capacity: 2h;
- expired choice: tới `first_invited_at+24h`;
- suspicious review và max-email-attempt: SLA admin 12h + reminder, không auto-refund;
- refund_pending retry cancel tới terminal, không bypass Service.

Deadline persist trong DB, restart không reset.

### L12-L14: **ĐÃ TÍCH HỢP**

- active attempt thì ẩn/khóa đổi email; `order_busy` có UX riêng;
- GET/dashboard hiển thị released tombstone + release reason;
- P0 phân biệt native Canva invite TTL (docs hiện nêu 30 ngày) với TTL shop 30 phút.

### QA bổ sung của v7

Cancel tombstone không chỉ là API rule mà còn là **serialization invariant**: `/invites` và `/cancel` tranh cùng PK `order_code` trong SQLite write transaction. Cancel commit trước -> invite đóng; invite commit trước -> cancel thấy held và cleanup. Không còn trạng thái “GET chưa thấy nhưng request cũ vẫn có thể resurrect sau refund”.

---

## 21. External facts đã kiểm tra (06/10/2026)

- Canva Admin API overview: https://www.canva.dev/docs/admin/
- Canva Help - Admin API availability (Enterprise, District, Campus): https://www.canva.com/help/set-up-admin-api/
- Create team invitation API, email-bound invite: https://www.canva.dev/docs/admin/api-reference/teams/create-team-invitation/
- Canva Help - manage members/invites, cùng email account: https://www.canva.com/help/manage-members/

Các fact này chỉ phục vụ P0 API gate/email-bound hypothesis; web UI thật vẫn phải được P0 xác nhận trước browser implementation.

---

## 22. Diff checklist cuối cho Opus

Theo điều kiện review vòng 3, reviewer chỉ cần kiểm nhanh 5 điểm sau thay vì review lại toàn tài liệu:

1. **R1:** `first_submit_at` + refund_pending-before-cancel + unknown-order tombstone + delayed `/invites -> 409 order_closed` đã đóng race refund/invite chưa?
2. **R2:** mọi pre-send email conflict chỉ release Team assignment, không release `order_reservation`, đã nhất quán toàn văn chưa?
3. **R3:** round limit đã được chặn ở admission + pre-click; post-click chỉ assert/persist physical truth, đã đúng chưa?
4. **R4:** bảng §7.16b đã phủ mọi hold reason và không còn slot giữ vô hạn chưa?
5. Test R1/R3/R4 + checklist L12-L14 đã đủ để **ký duyệt PLAN v7** chưa?
