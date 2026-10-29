# PLAN v8: delta trên v7 — chốt cơ chế Invite sau P0

v8 **không thay thế** v7. Đây là bản ghi đè có chủ đích các điểm P0 (2026-10-25)
đã chứng minh khác với giả định của v7. Mọi phần v7 không nhắc tới ở đây vẫn giữ
nguyên hiệu lực. Đọc kèm `P0_FINDINGS.md`.

---

## 0. Tóm tắt thay đổi so với v7

| # | v7 giả định | P0 chứng minh | v8 chốt |
|---|---|---|---|
| D1 | Browser worker **click Invite** trên UI rồi xác minh Pending (§7.5 b7–8) | Tạo invite bắt buộc token chống bot 1-lần do JS Canva mint; nhưng token **bind payload, không bind TLS** → mint trong browser rồi POST qua HTTP thuần được | Invite = **mint trong browser (intercept+abort) → replay POST bằng curl_cffi**. Không click gửi thật trên UI. |
| D2 | Đọc/scan/huỷ/đổi-role cần browser worker | Tất cả chạy **HTTP thuần curl_cffi + cookie**, không cần browser | Chỉ `create invite` đụng browser. Mọi op khác HTTP. |
| D3 | Role member (v7 §1 "ngoài phạm vi" không mời designer) | Chủ shop yêu cầu **Team brand designer** (`"C"`) | Invite mời **thẳng `"C"`**: chọn "Team brand designer" trong dialog trước confirm → browser mint token khớp payload-C → POST 200. **1 request.** |
| D4 | Concurrency browser mặc định 1 cho mọi op | Browser chỉ dùng cho create; op khác không tốn browser | Browser lock chỉ áp cho bước mint. Scan/huỷ/đổi-role chạy song song thoải mái qua HTTP. |
| D5 | Account chỉ nhập cookie (§7.7) | — | Thêm **flow login có hỗ trợ**: admin bấm "Thêm account" → service mở browser trên máy admin → admin login tay → tự lưu cookie (giống `p0_cdp_capture.py`). Vẫn giữ 4 format import của §7.7 làm đường phụ. |

Quyết định kiến trúc đã chốt (chủ shop, 2026-10-25): **Hướng A** (Service là
nguồn ghế duy nhất) + **nhiều account admin** (multi-team pool).

---

## 1. Ghi đè §3.3 — mô hình concurrency

Giữ priority queue của v7. Thay phần "global browser concurrency":

- **Browser chỉ cần cho bước mint-token của `create invite`.** Mỗi mint:
  mở/tái dùng 1 tab logged-in của account đó, mở dialog mời, điền email + chọn
  (hoặc để default) role, confirm, **chặn request `invitations/create` ở route
  layer và abort** để không tiêu token, lấy body + cookie live.
- **Per-account browser lock** vẫn bắt buộc: 1 account không mint song song (mỗi
  mint reload tab, dialog dùng chung DOM).
- Các op HTTP thuần (`pending`, `search_members`, `subscription find`,
  `update_role`, `delete`) **không nằm trong browser lock** — chạy song song,
  concurrency do rate-limit Canva quyết định (xem D-open O8).
- `CANVA_BROWSER_CONCURRENCY` mặc định = số account (mỗi account 1 tab độc lập),
  không phải 1 global. Chốt sau VPS load-test.

## 2. Ghi đè §7.5 — Browser worker: mint → POST (thay click)

Scheduler claim atomic giữ nguyên (`queued→inviting`, lease, worker_id).

Worker, khi tới bước side-effect (thay bước 7–9 của v7):

```text
6'. (giữ nguyên v7 b1–6: ensure_session, fresh-scan, full/already-member/pending check,
    tính candidate_round <=3, commit candidate_round + click_intent_at TRƯỚC side-effect)

7'. MINT: trong browser logged-in của account:
    - page.route("**/invitation/brand/invitations/create", handle) với handle = capture body+headers rồi route.abort("blockedbyclient")
    - mở dialog "Invite people", điền email
    - chọn role "Team brand designer" trong dialog (click combobox role bằng JS in-page để né overlay, rồi click option) TRƯỚC confirm
    - confirm
    - chờ intercept bắt được body; verify payload A[].B == role yêu cầu (vd "C")
    - token B/F/I do JS Canva mint khớp payload email+role; token B dùng-1-lần; abort giữ nó tươi cho đúng 1 POST

8'. SEND: curl_cffi.post(create_url, data=captured_body, headers=<x-canva-* + cookie live>, impersonate="chrome")
    - 200 + body có invitation.F (invite token) + .M (join link) -> thành công, role đã đúng
    - body chứa "RRS"/"security reasons" -> token hỏng (đã bị tiêu / payload lệch) -> fail, retry mint mới
    - 403 -> cookie/cf_clearance hỏng -> account health != ok

9'. DB transaction gán invite_round=candidate_round, invited_at, expires_at=now+30m (như v7 b9).
10'. emit invite.sent.
```

Ghi chú:
- **Chọn role TRONG dialog trước confirm** → token mint khớp payload-C ngay, mời
  1 request. Đã test xanh (`invite_lib.create(role="C")` → 200, pending role C).
- **Không patch role trong body SAU mint** (sửa `A[].B` sau mint = RRS vì token
  ký cả role). Lib verify `A[].B == role` trước khi POST, lệch thì abort.
- `update_role` HTTP thuần vẫn giữ để đổi role lời mời đã tồn tại (vd admin sửa
  tay), không dùng trong luồng invite chuẩn nữa.
- `click_intent_at` vẫn là write-ahead evidence trước mint (không phải trước
  click UI). Recovery §7.6 giữ nguyên: đọc trạng thái thật (Members/Pending) vì
  mint có thể đã POST xong trước khi crash.

### 2.1 Recovery (§7.6) — điều chỉnh nhỏ

Cùng logic v7, chỉ đổi nghĩa "side-effect window": window mở từ lúc POST
curl_cffi được gửi (không phải lúc click). Vì POST đồng bộ và trả status ngay,
worker **persist kết quả POST (invitation.F) vào attempt trước khi clear lease**
→ recovery đọc được "đã gửi hay chưa" chính xác hơn v7. Nếu crash giữa POST và
persist: reconcile theo Pending như v7.

## 3. Ghi đè §1 "Ngoài phạm vi" — role

v7 ghi chỉ mời Member. v8: **mời Team brand designer (`"C"`)** là mặc định sản
phẩm. Enum role Canva: `"B"`=member, `"C"`=brand designer, `"A"`=admin (chưa
dùng). `teams` hoặc `pools` có cột `invite_role` default `"C"`, admin đổi được
qua Sheets (khớp §7.10 metadata-in-Sheets).

## 4. Bổ sung §7.7/§7.8 — flow "Thêm account" (2 đường)

Giữ nguyên "Service tuyệt đối không tự login, không gõ credential". Nút "Thêm
account Canva" trong Admin UI cho admin **chọn 1 trong 2 đường** nhập session:

### Đường 1 — admin tự dán cookie (ĐƯỜNG CHÍNH, D5 + yêu cầu chủ shop 2026-10-25)

Admin UI có form "Dán cookie / session" để admin tự điền. Nhận **4 format**
(§7.7), auto-detect theo nội dung:

```text
Admin UI: "Thêm account Canva" -> tab "Dán cookie"
 -> textarea + dropdown chọn format (hoặc Auto):
    1. Playwright storage_state JSON   (đối tượng có khoá "cookies":[...])
    2. Cookie-Editor JSON              (mảng [{name,value,domain,...}])
    3. Netscape cookies.txt            (dòng tab-separated, có "# Netscape")
    4. Cookie header                   ("name1=val1; name2=val2; ...")
 -> service parse -> validate -> CHỈ giữ cookie domain canva.com cần thiết
    (tối thiểu: CAZ, CAU, CID, CUI, cf_clearance, __cuid, __cf_bm; drop phần thừa)
 -> mã hoá rồi UPSERT account (§7.8 b1–9: test session, đọc owner, discover Teams)
 -> health-check ngay; cookie hỏng/thiếu -> báo lỗi rõ cột nào thiếu, không lưu account dở
```

Cookie Sam đã có sẵn (vd export từ trình duyệt hằng ngày) → dán thẳng, không
cần mở browser. Nhanh nhất cho admin.

Validate bắt buộc (trust boundary):
- Parse fail / không phải JSON/Netscape/header hợp lệ → từ chối, chỉ rõ lý do.
- Thiếu cookie đăng nhập cốt lõi (CAZ/CAU/CID/CUI) → từ chối, liệt kê cookie thiếu.
- Chỉ lưu cookie domain `canva.com`/`www.canva.com`; tuyệt đối không echo giá trị
  cookie ra log/response (secret). Tham chiếu theo tên cookie, không theo giá trị.
- Lưu mã hoá (§12.1), không bao giờ ghi plaintext vào DB/Sheet/log.

### Đường 2 — browser-login tự lưu (D5, tiện khi chưa có cookie)

```text
Admin UI: "Thêm account Canva" -> tab "Đăng nhập bằng trình duyệt"
 -> service chạy tool kiểu p0_cdp_capture.py TRÊN MÁY ADMIN:
    - mở 1 trình duyệt thật (Thorium/Chrome) profile riêng, port CDP, trang canva.com/login
    - admin tự đăng nhập tay (email/OTP/captcha) — service KHÔNG đụng credential
    - poll CDP: thấy tab canva logged-in -> storage_state(path) + đọc cookie
 -> cùng pipeline validate + mã hoá + UPSERT như Đường 1
```

Ghi chú chung:
- Browser login chạy **trên máy admin**. Cookie gồm `cf_clearance` gắn IP máy admin.
- **Rủi ro chưa giải (O-VPS):** service chạy VPS (IP khác). Lúc VPS mint create,
  Cloudflare có thể chặn vì `cf_clearance`/IP lệch, hoặc Canva gửi RRS.
  → **Gate bắt buộc trước production:** test mint trên VPS + Xvfb với cookie
  nhập từ máy admin. Nếu chặn: (i) login/dán cookie ngay trên VPS qua VNC, hoặc
  (ii) mint create ở agent nhỏ tại máy admin. Chốt sau test. Áp cho cả 2 đường.
- Dù nhập đường nào, health-check §7.9 phải phát hiện cookie hết hạn/bị thu hồi
  và báo admin re-nhập (đặc biệt `cf_clearance`/`__cf_bm` TTL ngắn).

## 4b. Điều tra no-browser cho create (2026-10-25) — ĐÃ ĐÓNG

Chủ shop yêu cầu thử thoát browser hoàn toàn cho bước create. Đã điều tra tới
đáy. **Kết luận: không khả thi cho production. Chốt hybrid (browser chỉ mint).**

Cơ chế anti-bot của create:
- Payload create cần block `D = {G:assessId, B:[{A:"B",...},{A:"F",...}]}`.
- `B` = token **Castle.io** (anti-bot thương mại). `F` = fingerprint. `I` =
  reCAPTCHA Enterprise (chỉ assess cần).
- Luồng: `POST assess (B+F+I) → assessId`, rồi `POST create (assessId + B+F)`.

Đã thử (có số liệu, token B byte-length):
- Chạy Castle VM (module bundle 236954) trong **Node thuần** (vm context, DOM
  stub): mint ra token nhưng **808 byte** (browser nóng = **1936 byte**).
- Node + full network (fetch/XHR thật): token **1078 byte**, VM **không gọi
  server nào** (NET=[]) → token nóng không nhờ handshake, thuần crypto local.
- Node + warmup (`api.page()` set `$j=true`): **1078 byte**, magic byte đổi
  nhưng vẫn cụt.
- **jsdom + node-canvas** (DOM thật trong Node, vẫn no Chromium): **1062
  byte**, NET=[]. Vẫn lạnh.
- Cô lập sạch: lấy body assess thật (intercept+abort), **swap chỉ field B** bằng
  token Node → assess **RRS** (`A:"C"`). Control (body nguyên) → **pass**
  (`A:"B"`). → B là token DUY NHẤT chết khi mint ngoài browser.
- Fingerprint **cosmetic**: spoof canvas/WebGL/Audio bằng hằng số trong browser
  vẫn mời được → server không check nội dung signal, chỉ check **envelope mã
  hoá** của Castle.

Root cause: token nóng 1936 byte = cấu trúc tất định; gap ~874 byte là các
collector nội bộ Castle (`xT/LT/TT/jT/kT` đọc store `sL`, nạp bởi `RT→HL/PL/XL`)
+ pipeline crypto `Gj` nhiều tầng. Node/jsdom không nạp đủ store → envelope cụt
→ server chấm bot.

Vì sao không reverse tiếp (hướng B đã bác):
- Effort nhiều ngày→tuần (reverse `Gj` + collectors + bootstrap `Ku`).
- Brittle: Castle xoay obfuscation + Canva bump bundle → gãy định kỳ.
- Rủi ro ban: token sinh ngoài runtime chuẩn có thể bị Castle đánh dấu → Canva
  ban account → mất ghế thật của khách trả tiền.

**Chốt:** create buộc mint B trong browser thật. Mọi thao tác khác HTTP thuần.
Tool điều tra lưu ở `vhps-canva-service/tools/` + `vm_port/` (giữ làm bằng
chứng, không dùng production).

## 5. Hợp đồng lib (đã có, dùng cho implement)

`vhps-canva-service/tools/invite_lib.py` (P0, sẽ chuyển vào `worker/` khi code
thật):

| Hàm | Browser? | Token? | Đã test |
|---|---|---|---|
| `create(page, ctx, brand, email, role="C")` → (status, body) | có (mint) | tự mint, khớp role | ✅ 200, role C 1 request |
| `update_role(brand, email, role, cookies)` | không | không | ✅ 200 |
| `delete(brand, email, cookies)` | không | không | ✅ 200 |
| `pending(brand, cookies)` → list | không | không | ✅ |
| `connect()` → (p, ctx, page) | — | — | ✅ |

Endpoint + body: xem bảng trong `P0_FINDINGS.md`.

## 6. Còn mở (gate trước code browser thật / production)

- **O-VPS (chặn nhất):** mint create trên VPS + Xvfb + cookie-từ-máy-admin có
  qua Cloudflare không. Phải test thật.
- **O7:** invite có bind email không (đổi email sau mint — chưa thử, nhưng D1
  cho thấy B ký payload nên gần như chắc là có).
- **O8:** rate limit mời/scan liên tục trên 1 cookie (ảnh hưởng concurrency HTTP ở §1).
- **O-session:** `cf_clearance` TTL ngắn (`CCDA` hết hạn 2026-11-24) — health-check
  §7.9 phải phát hiện và cảnh báo re-login sớm.

Mọi thứ khác theo v7.
