# PLAN v9: Delta trên v7 & v8 — Hoàn tất Reverse-Engineer Castle.io (`B`) + Fingerprint (`F`) & Luồng Invite Thuần Python 100%

v9 **ghi đè §1, §2, §4b, §5 của v8** sau khi hoàn tất giải mã nhị phân & mật mã 100% của cả hai token chống bot:
- **`"B"` (Castle.io Request Token — webpack module `236954`, wrapper `345081`):** Đúc thuần Python (~2022 ký tự Base64URL), khớp **bit-for-bit (`100%`)** với token thật từ Chrome 156.
- **`"F"` (Canva Fingerprint Token — webpack module `421141`, chunk `23004`):** Đúc thuần Python (~8188 ký tự Base64), khớp **bit-for-bit (`100%`)** với token thật từ Chrome 156 và đồng bộ chéo toàn bộ thông số phần cứng với `"B"`.

Mọi phần của [PLAN_CANVA_AUTO_INVITE_v7.md](./PLAN_CANVA_AUTO_INVITE_v7.md) và [PLAN_CANVA_AUTO_INVITE_v8.md](./PLAN_CANVA_AUTO_INVITE_v8.md) không bị ghi đè tại đây vẫn giữ nguyên hiệu lực.

---

## 0. Tóm tắt thay đổi so với v8

| # | v8 chốt | v9 chứng minh & giải quyết | v9 chốt |
|---|---|---|---|
| **D1** | `create invite` bắt buộc mở browser để mint token `"B"`, intercept + abort rồi replay qua `curl_cffi` | Đã reverse-engineer 100% giao thức nhị phân, XXTEA, XOR và 5 bucket TLV của Castle (`236954`) + Fingerprint (`421141`). Đúc trực tiếp `"B"` và `"F"` trong Python chỉ từ cookie `__cuid`. | **Đường chính:** `create_headless(brand, email, cookies, role="C")` chạy **HTTP thuần (`curl_cffi`) + cookies**, lấy token `"I"` qua Microservice `tools/i_token_server.py` (`CANVA_I_TOKEN_URL`) để các máy worker **không cần cài trình duyệt hay Playwright**. Giữ `create(page, ctx, ...)` làm fallback dự phòng. |
| **D2** | Tại sao Node/jsdom ở v8 chỉ ra token `808`–`1078` byte và bị RRS (`A:"C"`)? | Trong jsdom thiếu WebGL, Canvas 2D thực, AudioContext, WebGPU, SpeechSynthesis, Web Worker, `window.chrome` $\to$ hàng loạt field TLV trong `sL[0..4]` bị rơi và cờ phát hiện giả lập bật. | Dùng Golden Profile Chrome 156 (`tools/castle_chrome_profile.json`) kết hợp bộ mã hóa động `tools/castle_codec.py` tái mã hóa chuỗi XXTEA theo `init_ts_ms` mới và co giãn thông số hành vi chuột/phím `xv()`. |
| **D3** | Tại sao `p0_fp_spoof_test.py` ở v8 tưởng rằng fingerprint chỉ là "cosmetic"? | `SPOOF_JS` chạy **4 giây sau** `DOMContentLoaded`, khi `configure({ pk })` của Castle đã thu thập và cache xong `sL[0..4]` trong RAM. | Bắt buộc giữ nguyên vẹn 5 bucket phần cứng Chrome 156 và 5 bất biến chéo (Cross-Field Invariants) khi đúc `"B"` và `"F"`. |
| **D4** | Concurrency phụ thuộc vào `CANVA_BROWSER_CONCURRENCY` và browser lock khi mint | Đúc `"B"` + `"F"` trong Python tốn `< 2 ms` CPU; token `"I"` không gắn với cookie tài khoản nên 1 `i_token_server.py` (không cần đăng nhập Canva) cấp chung cho toàn bộ tài khoản và toàn bộ máy worker. | Không còn browser UI lock trên đường chính. Chỉ giữ **per-account rate-limit lock** khi gọi cặp HTTP `assess` $\to$ `create`. |

---

## 1. Giải phẫu kỹ thuật: Token `"B"` (Castle.io — module `236954`)

Canva khởi tạo Castle SDK ở module `345081` với Publishable Key cố định:
```text
pk = "pk_pxSwi3mzvEdESPPN5zA5Qb9QhsJsY14e"
```
Hàm `createRequestToken()` (không nhận tham số; việc gắn với `email` và `role` do API `/_ajax/requestriskscoring/assess` đảm nhiệm thông qua `assessId`) gọi `Gj()` đóng gói token qua **6 tầng** từ trong ra ngoài:

### 1.1. Tầng 1 — 5 Bucket tín hiệu phần cứng & trình duyệt (`Kj([xT(), LT(), TT(), jT(), kT()])`)
- Lưu trong `sL[0..4]` với 5 tag header `Bj = [0, 4, 7, 8, 9]`.
- Mỗi bucket mở đầu bằng `uint16_be = ((tag & 0x7ff) << 5) | (field_count & 0x1f)`.
- Mỗi entry TLV có byte đầu `(field_id << 3) | wire_type` với 7 kiểu:
  - `WT_FALSE = 1`, `WT_TRUE = 2` (0 byte value)
  - `WT_ENUM = 3` (1 byte enum)
  - `WT_STR = 4` (`Co`: 1 byte độ dài + chuỗi UTF-8 mã hóa XXTEA)
  - `WT_VARINT = 5` (1 byte nếu $\le 127$, ngược lại 2 byte big-endian bật bit `0x8000`)
  - `WT_FLOAT10 = 6` (1 byte `round(val * 10)`)
  - `WT_RAW = 7` (`ep`: bitmask `Sh`, cặp số nguyên `LL`/`bL`, MurmurHash3-32 `wL`, chuỗi dài `Ro`, mảng float `ML`/`RL`, hoặc hex cố định)
- **Mã hóa chuỗi nội bộ (`Co` / `Ro`):** Mọi chuỗi trong `sL[0..4]` đều được mã hóa bằng **XXTEA** (`bi`, $\Delta = \text{0x9E3779B9}$) với khóa 128-bit phụ thuộc vào `field_id` và **32-bit thấp của `init_ts_ms`**:
  $$\text{Key}_{\text{str}} = [\text{field\_id},\ \text{init\_ts\_ms} \bmod 2^{32},\ 4028559294,\ 2654884654]$$

### 1.2. Tầng 2 — Nhật ký sự kiện DOM (`qj(Fj())`)
- Gồm 2 byte `byte_len`, theo sau bởi `0x00` (version) + `uint16_be(event_count)`.
- Mỗi sự kiện mã hóa mã sự kiện `ei` (`click=0`, `focusin=7`, `keydown_char=19`, `mousemove_sample=21`, `pause=22`, ...), cờ `0x80` (có target DOM element: `tag_idx`, `input_type_idx`, và byte XOR checksum `ou()` của `id`/`name`) và cờ `0x40` (dữ liệu phụ).

### 1.3. Tầng 3 — Khối thống kê hành vi chuột & bàn phím (`Uj(n, Ov(), xv(), Ws()) + 0xff`)
- Header 3 byte: `(6 << 20) | (2 << 16) | bitmask_15bit(Ov())`.
- **`xv()` (224 byte minifloat):** Mã hóa 224 chỉ số thống kê quỹ đạo chuột (vận tốc, gia tốc, jerk, sai số đường cong Bézier bậc 2/3 `ns(2)`/`ns(3)`, fitting cung tròn `ts()`, skewness `zv()`, kurtosis `Hv()`, Shannon entropy `Pv()`) và nhịp gõ phím bằng 2 định dạng minifloat 1-byte:
  - `du` (bit 7 = `0`, 3-bit exponent, 4-bit mantissa, cộng bù `+14.0` khi giải mã) cho các giá trị $> 1$.
  - `pu` (bit 7 = `1`, 3-bit exponent, 4-bit mantissa, mũ âm) cho các tỷ lệ trong $[0, 1]$.
  - `0xff` biểu diễn `null`.
- **`Ws()` (11 byte + 1 byte độ dài `0x0b`):** Bộ đếm sự kiện nén log2 (`Es`) + byte kết thúc `0xff`.

### 1.4. Tầng 4 — Mã hóa mốc thời gian `xu(ts)` & Hai lớp XOR xoay vòng nibble (`di`)
- Hàm `xu(ts_ms)` mã hóa mốc thời gian mili-giây thành 6 byte (12 ký tự hex):
  - `sec = round(ts_ms / 1000) - 1535000000` (4 byte hex), `ms = ts_ms % 1000` (2 byte hex).
  - Vì chữ số hex đầu của `sec` và `ms` luôn là `'0'`, nibble khóa ngẫu nhiên được lưu trực tiếp tại `enc[7]` và `enc[11]`, cho phép giải mã chính xác tới từng mili-giây `init_ts_ms` và `mint_ts_ms`.
- Hai lớp XOR xoay vòng nibble (`di`):
  - `inner_di = di_xor(payload_hex, mint_ts_enc, 4, mint_ts_enc[3])`
  - `outer_di = di_xor(mint_ts_enc + inner_di, cid, 8, cid[9])`

### 1.5. Tầng 5 & 6 — Khung Inner, XXTEA lớp ngoài (`bi`), `Qx` XOR & Base64URL
- Khung Inner: `full_inner = init_ts_enc (6B) + "2901" (2B) + pk[3:] (32B ASCII) + cid (16B UUIDv4) + outer_di`.
- Mã hóa toàn bộ `full_inner` bằng **XXTEA** với khóa cố định:
  $$\text{Key}_{\text{outer}} = [1164413191,\ 3891440048,\ 218959117,\ 2746598870]$$
- Thêm header `"0d" + pad_len (1B)`, byte kiểm tra độ dài `len(t_hex) & 0xff`, XOR với byte ngẫu nhiên `Qx` ở đầu và encode Base64URL.

---

## 2. Giải phẫu kỹ thuật: Token `"F"` (Canva Fingerprint — module `421141`, chunk `23004`)

Từ bundle `fbbe008c4d62ef4a.js` (module `421141`), class `vId` tạo token `"F"` qua 2 hàm `pId` và `qId`:
1. **`pId` thu thập 32 thuộc tính trình duyệt (`mda[0..31]`):**
   - `0`: `navigator.appVersion`, `1`: `OfflineAudioContext` triangle sum, `2`: `productSub`, `3`: Canvas 1 `y9` hashes, `4`: `[colorDepth, pixelDepth]`, `5`: `matchMedia` color-gamut, `6`: `cookieEnabled`, `7`: byte thứ 3 của `Float32Array([NaN])` (`127`), `8`: `hardwareConcurrency` (`12`), `9`: `deviceMemory` (`16`), `10`: `devicePixelRatio` (`1`), `11`: `doNotTrack`, `12`: `buildID`, `13`: IndexedDB `rrs` UUID, `14`: `[language, languages]`, `15`: `localStorage.rrsid` UUID, `16`: `oscpu`, `17`: `pdfViewerEnabled`, `18`: `platform` (`"Win32"`), `19`: `[screen.width, screen.height, screen.availWidth, screen.availHeight]` (`[1920, 1080, 1920, 1032]`), `20`: `timezoneOffset` (`-420`), `21`: `touchSupport`, `22`: `userAgent`, `23`: `vendor`, `24`: `[UNMASKED_VENDOR_WEBGL, UNMASKED_RENDERER_WEBGL]`, `25`: Canvas 2 SHA-256 hashes, `26`: `enumerateDevices`, `27`: `Object.keys(Navigator.prototype)`, `28`: chuỗi 22 trạng thái `navigator.permissions`, `29`: SHA-256 `navigator.plugins`, `30`: `[!!localStorage, !!indexedDB]`, `31`: `Intl` timeZone (`"Asia/Saigon"`).
2. **`qId` đóng gói 32 thuộc tính + `b[32] = Date.now().toString()`:**
   - Chọn số ngẫu nhiên $c \in [0, 65535 - 33)$.
   - Với mỗi chuỗi $f = b[h]$ ($h \in [0..32]$) và bộ tích lũy $e$ (khởi tạo $e = c$): đảo ngược chuỗi $f$, tính $(f.\text{charCodeAt}(m) + h + e) \bmod 65535$, ghi vào mảng `uint16` little-endian, encode Base64 và cập nhật $e = (e + |f|) \bmod 65535$.
   - Hoán vị Fisher–Yates mảng $(d, b)$ và trả về `btoa(JSON.stringify([c, d, b, 3]))`.

---

## 3. Các bất biến bắt buộc (Invariants) khi đúc `"B"` và `"F"`

Bộ đúc trong `tools/castle_codec.py` đảm bảo tự động **6 bất biến** sau:
1. **Khóa XXTEA chuỗi theo `init_ts_ms`:** Mọi chuỗi `WT_STR` (`Co`) và `WT_RAW` (`Ro`) trong `sL[0..4]` được mã hóa lại bằng `init_ts_ms & 0xFFFFFFFF` mới.
2. **Phút UTC khởi tạo (`sL[2][4]` — `gm_initUtcMinutes`):** Luôn bằng `datetime.fromtimestamp(init_ts_ms / 1000, UTC).minute`.
3. **Hiệu kích thước cửa sổ (`sL[1][24]` — `em_outerMinusInnerDims`):** Luôn bằng `[outerWidth - innerWidth, outerHeight - innerHeight]` từ `sL[2][18]`.
4. **Đồng nhất User-Agent giữa Main Thread và Worker:** `sL[0][12]` (`yp_userAgent_Ro`), `sL[4][9]` (`Sy_swUserAgent`), `F[22]` (`fId_userAgent`), và `F[0]` (`KHd_appVersion`) luôn khớp nhau.
5. **Thứ tự thời gian hành vi `xv()`:** Các chỉ số `performance.now()` (`xv[6]`, `xv[53] = Kl.bn`, `xv[54] = Kl.wn`, `xv[202..211]`) luôn được co giãn tỷ lệ theo `delta_ms = mint_ts_ms - init_ts_ms` sao cho $0 < \text{first\_event} < \text{Kl.bn} < \text{Kl.wn} \le \text{delta\_ms}$.
6. **Đồng nhất phần cứng & định danh phiên giữa `"B"` và `"F"`:**
   - `"B"` và `"F"` dùng chung `cid = cookies["__cuid"]`, `hardwareConcurrency = 12`, `deviceMemory = 16`, `screen = [1920, 1080, 1920, 1032]`, `timeZone = "Asia/Saigon"`, và `webglUnmaskedRenderer`.
   - `F[13]` (`IndexedDB.rrs`) và `F[15]` (`localStorage.rrsid`) được dẫn xuất tất định (`uuid5`) từ `__cuid` nên cố định xuyên suốt vòng đời phiên của account.

### 3.1. Kiến trúc Chống Gom Cụm Đa Tài Khoản (Per-Account Hardware Persona) & Biến Thiên Hành Vi Theo Request (`jitter_behavior_xv_ws`)

Để tránh 2 rủi ro bị Castle.io / Canva RRS gắn cờ khi chạy nhiều tài khoản ở quy mô lớn:
1. **Rủi ro Intra-Account Device Churn (Đổi phần cứng liên tục trên cùng 1 tài khoản):** Nếu mỗi request random GPU/CPU/Screen khác nhau trong khi `CAZ` và `__cuid` giữ nguyên, Castle phát hiện bất thường thiết bị ngay lập tức.
2. **Rủi ro Inter-Account Fingerprint Clustering & Replay (Nhiều tài khoản trùng hệt phần cứng và vector chuột 224-byte):** Nếu 50 tài khoản dùng chung 1 mã hash Canvas/WebGL hoặc gửi lặp lại cùng một chuỗi 224 byte `xv()` giống hệt nhau, hệ thống chống lạm dụng sẽ gom cụm (cluster) các tài khoản.

`tools/castle_codec.py` giải quyết triệt để bằng mô hình **2 tầng**:

- **Tầng A — `derive_account_persona(cid)` (Cố định theo từng tài khoản `__cuid`, khác biệt giữa các tài khoản):**
  - Dùng `HMAC-SHA256(seed=cid)` để sinh tất định một hồ sơ phần cứng thực tế cho riêng tài khoản đó từ tập cấu hình thật (`HARDWARE_GPU_POOL`, `HARDWARE_CPU_RAM_POOL`, `HARDWARE_SCREEN_POOL`).
  - Đồng bộ 100% giữa `"B"` và `"F"`:
    - **GPU (`UNMASKED_VENDOR_WEBGL` / `UNMASKED_RENDERER_WEBGL`):** Khớp giữa `sL[0][19]` (`Tp_webglUnmaskedRenderer`), `sL[3][26]` (`sy_webglUnmaskedRendererDirect`), `sL[3][2]` (`Bm_webgpuArchitecture`) và `F[24]` (`[vendor, renderer]`).
    - **CPU & RAM (`hardwareConcurrency`, `deviceMemory`):** Khớp giữa `sL[0][6]`, `F[8]` và `sL[0][3]` (`WT_FLOAT10`), `F[9]` (chỉ chọn các cặp hợp lệ của Chromium như `(8, 8)`, `(12, 16)`, `(16, 16)`, `(20, 16)`, `(24, 16)` để không tràn byte `WT_FLOAT10`).
    - **Màn hình & Cửa sổ (`screen`, `availScreen`, `inner/outerDims`):** Khớp giữa `sL[0][4]` (`lp_screenDims`), `sL[2][18]` (`Cm_windowInnerOuterDims`), `sL[1][24]` (`em_outerMinusInnerDims = outer - inner`) và `F[19]`.
    - **Nhiễu vi sai Phần cứng (Canvas / Audio / TextMetrics):** Mỗi tài khoản có mã băm Canvas (`sL[0][13]` `bp_canvasTextHash`, `sL[0][18]` `Lp_canvasCirclesHash`), SHA-256 Canvas (`F[3]`, `F[25]`), mẫu `TextMetrics` (`sL[2][16]`), `audioBaseLatency` (`sL[2][11]`), và tổng xung tam giác `OfflineAudioContext` (`F[1]`) cố định riêng.
  - **Không bao giờ chạm vào hằng số Engine V8/Blink:** Giữ nguyên `sL[0][22] = 33` (`Cp_evalToStringLen`), `sL[2][23] = 58.0` (`Fm_mathTrigFingerprint_RL`), `sL[0][30]` (`zp_navigatorProtoHash`), `F[7] = 127` (`Float32Array([NaN])`), và toàn bộ bitmask kiểm tra prototype tampering (`sL[1][10]`, `sL[1][13]`, `sL[1][16..17]`, `sL[1][20..21]`, `sL[1][23]`).

- **Tầng B — `jitter_behavior_xv_ws(beh, delta_ms, rng)` (Biến thiên tự nhiên theo từng request):**
  - Thay vì giữ cố định mảng `xv()` 224 byte, mỗi lần đúc token `"B"` sẽ biến thiên các nhóm chỉ số thống kê chuột & phím theo hệ số tương quan (`vel_scale`, `dist_scale`, `key_scale`) kết hợp nhiễu vi mô ($\pm 1.5\%$), nhờ đó **bảo toàn tuyệt đối thứ tự phân vị toán học** ($\text{min} \le \text{median} \le p_{90} \le p_{95} \le p_{99} \le \text{max}$) và bất đẳng thức thời gian ($0 < \text{first\_ev} < \text{Kl.bn} < \text{Kl.wn} \le \Delta t$).
  - Làm nhiễu nhẹ bộ đếm sự kiện `Ws()` (11 byte) tương ứng với thời lượng phiên trên trang.

---

## 4. Ghi đè §2 của v8 — Luồng Worker Invite (`create_headless`), 3 Bất Biến RRS & Kiến trúc I-Token Microservice (`i_token_server.py`)

### 4.1. Phân tích Nguyên nhân Gốc rễ Lỗi `assess_rejected` / `create_rejected` (Bản vá v9.1)

Qua đối chiếu thực nghiệm trên tài khoản thật (`acc2`, brand `BAG6XrpQdbQ`) cùng giải mã cặp request `assess` + `invitations/create` trong `secrets/p0_net/acc2_invite*.json` và JS bundle của Canva (`mod_681408.js`, `mod_669155.js`, `mod_327285.js`), Canva RRS áp dụng **3 chốt kiểm tra bắt buộc** sau:

1. **Bất biến Header `x-canva-user` vs `x-canva-active-user` (Tránh HTTP `403 forbidden`):**
   - Cookie `CAU` là chuỗi Base64 chứa JSON: `{"A": "<user_id>", "B": "<brand_id>"}` (ví dụ `{"A": "UAG6Xtp6OhA", "B": "BAG6XrpQdbQ"}`).
   - Header `x-canva-active-user` nhận nguyên chuỗi Base64 `CAU`, nhưng **`x-canva-user` bắt buộc phải là User ID đã giải mã (`cau_json["A"]`, tức `"UAG6Xtp6OhA"`)** kèm `"x-canva-accept-prefix": "no-prefix"`. Nếu truyền nguyên chuỗi Base64 `CAU` vào `x-canva-user`, endpoint `/_ajax/invitation/brand/invitations/create` lập tức trả về `403 {"statusCode":403,"error":"forbidden"}`.

2. **Bất biến Đồng bộ Chéo Cặp Token `(B1, F1)` của `assess` và `(B2, F1)` của `create` (Tránh `create_rejected` / `RRS` ở bước 2):**
   - Trong bundle của Canva (`PXS.dPj` ở `mod_669155.js` và `CB` ở `mod_681408.js`):
     ```js
     let g = [this.o4e({action: e, parentSpan: d}), this.Dmi({parentSpan: d})];
     h ||= await this.pHp({store: a, I9a: b, dhh: c, parentSpan: d}); // Gọi requestriskscoring/assess
     let k = (await Promise.all(g)).filter(__c.Wa);
     return Xb(this.$sb(k, h.vna));
     ```
   - Mảng Promise `g` (đúc `B2` cho `create` và lấy `F`) được khởi chạy **ngay trước khi** gọi `await this.pHp(...)` (`assess` — đúc `B1` và lấy `F`). Hệ quả là máy chủ Canva RRS kiểm tra chéo giữa request `assess` (gắn với `assessId`) và request `invitations/create`:
     - **Chuỗi `F` trong `assess` và `F` trong `create` phải giống hệt nhau 100% (`F2 === F1`)** vì `this.Dmi()` (module `421141`) trả về cùng một Promise `F` đã cache trên trang. Nếu gọi `mint_f_token()` 2 lần riêng biệt tạo ra 2 chuỗi `F1 != F2` khác timestamp/permutation, bước `create` sẽ bị từ chối với `{"A?": "B", "A": "G", "B": "We can’t send your invitations for security reasons... RRS-..."}`.
     - **`B2` (`create`) và `B1` (`assess`) được đúc đồng thời trên cùng một trạng thái bộ nhớ trang:** cả hai có cùng `init_ts_ms`, cùng danh sách sự kiện DOM `events`, cùng vector hành vi chuột/phím 224-byte `behavior.xv` (tức dùng chung seed `rng`), và mốc thời gian đúc của `B2` sớm hơn `B1` đúng ~2ms (`mint_ts_ms(B2) = mint_ts_ms(B1) - 2`). Nếu đợi `assess` trả về sau ~400ms mới đúc `B2` với vector `xv` khác, RRS sẽ phát hiện lệch pha và trả về `create_rejected`.

3. **Bất biến Token `"I"` (reCAPTCHA Enterprise) & Kiến trúc Tách Rời Trình Duyệt (`tools/i_token_server.py`):**
   - Cấu hình `/_ajax/requestriskscoring/config/actions` của Canva quy định cho `CREATE_BRAND_INVITATIONS`:
     `{"A": [{"A": "B", "B": false}, {"A": "I", "B": false}, {"A": "F", "B": true}]}` (`"B": false` = bắt buộc).
   - **Đặc tính mấu chốt đã chứng minh thực nghiệm:** Token `"I"` chỉ được Google ký trên bộ ba `(sitekey="6LcUC1Ur...", action="CREATE_BRAND_INVITATIONS", origin="https://www.canva.com")` và **hoàn toàn KHÔNG phụ thuộc vào cookie tài khoản Canva (`CAZ`, `__cuid`) hay phiên đăng nhập**!
   - Một tab trình duyệt ẩn với profile tạm rỗng (unauthenticated) mở tại `https://www.canva.com/login` có thể đúc token `"I"` hợp lệ (`2361` ký tự, Score `0.9`, `< 150 ms`/token) dùng cho **bất kỳ tài khoản Canva nào** và **bất kỳ máy worker nào**.
   - Do đó, hệ thống cung cấp **`tools/i_token_server.py`** (HTTP Microservice độc lập):
     - **Trên 1 máy chủ / host duy nhất:** Chạy `python tools/i_token_server.py --host 0.0.0.0 --port 8787` (tự động mở ngầm 1 tab không cần đăng nhập trên `https://www.canva.com/login`, không cần thư mục `acc2_browser_profile`).
     - **Trên mọi máy khác / worker / container:** Không cần cài trình duyệt hay Playwright. Chỉ cần đặt biến môi trường `CANVA_I_TOKEN_URL=http://<server-ip>:8787/mint-i` (hoặc truyền `--i-token-url`). Worker gọi `GET /mint-i` qua HTTP thuần để lấy `i_token`, đúc `B` + `F` bằng Python thuần và gửi `assess` $\to$ `create`.

### 4.2. Quy trình Thực thi Chuẩn trong `invite_lib.create_headless(brand, email, cookies, role="C")`

```text
7''. CHUẨN BỊ TOKEN ĐỒNG THỜI (Khớp 1:1 với mod_681408.js):
    - Giải mã CAU cookie -> lấy user_id = json.loads(b64decode(CAU))["A"] cho header x-canva-user
    - Lấy cid = cookies.get("__cuid"), now_ms = int(time.time() * 1000), init_ts_ms = now_ms - 11050
    - Khởi tạo seed chung: seed = random.randrange(1 << 30)
    - Đúc F dùng chung: f_shared = mint_f_token(cid=cid, ts_ms=now_ms - 5, rng=Random(seed))
    - Đúc B2 (cho create): b2 = mint_castle_token(cid=cid, init_ts_ms=init_ts_ms, mint_ts_ms=now_ms - 2, warm=True, rng=Random(seed))
    - Đúc B1 (cho assess): b1 = mint_castle_token(cid=cid, init_ts_ms=init_ts_ms, mint_ts_ms=now_ms, warm=True, rng=Random(seed))
    - Lấy I token: use_i = acquire_i_token(i_token=i_token, i_token_url=i_token_url)
      (ưu tiên gọi HTTP tới CANVA_I_TOKEN_URL / i_token_server.py -> máy worker không cần browser)

8''. BƯỚC 1 — ASSESS (HTTP thuần — curl_cffi, impersonate="chrome"):
    - POST https://www.canva.com/_ajax/requestriskscoring/assess
      Header:
        x-canva-request: assess
        x-canva-brand: <brand>
        x-canva-authz: <CAZ>
        x-canva-user: <CAU.A>
        x-canva-active-user: <CAU>
        x-canva-accept-prefix: no-prefix
      Body:
        {
          "C": {"A?": "W", "B2": brand, "B3": [{"B8": {"B": email}, "B9": role}], "B4": true},
          "G": {
            "B": [{"A": "B", "B": b1}, {"A": "F", "B": f_shared}, {"A": "I", "B": use_i}],
            "F": "https://www.canva.com/settings/people"
          }
        }
    - Kiểm tra response: parsed["A"] == "B" -> lấy assess_id = parsed["F"]

9''. BƯỚC 2 — CREATE (HTTP thuần — curl_cffi, impersonate="chrome"):
    - POST https://www.canva.com/_ajax/invitation/brand/invitations/create
      Header:
        x-canva-request: createbrandinvitations
        x-canva-brand: <brand>
        x-canva-authz: <CAZ>
        x-canva-user: <CAU.A>
        x-canva-active-user: <CAU>
        x-canva-accept-prefix: no-prefix
      Body:
        {
          "K": brand,
          "A?": "A",
          "A": [{"A": email, "B": role}],
          "B": true,
          "D": {
            "B": [{"A": "B", "B": b2}, {"A": "F", "B": f_shared}],
            "F": "https://www.canva.com/settings/people",
            "G": assess_id
          }
        }
    - Kiểm tra response: status == 200 và parsed.get("A?") == "A" (nếu parsed.get("A?") == "B" là lỗi RRS -> trả về create_rejected).
```

---

## 5. Hợp đồng thư viện & CLI (Cập nhật §5 của v8 & v9.1)

| File / Hàm | Cần Browser trên máy Worker? | Mô tả | Trạng thái |
|---|---|---|---|
| `tools/castle_codec.py :: mint_castle_token()` | **Không** | Đúc token `"B"` (Castle.io ~2022 chars) thuần Python | ✅ Unit-tested (bit-exact round-trip) |
| `tools/castle_codec.py :: mint_f_token()` | **Không** | Đúc token `"F"` (Canva Fingerprint ~8188 chars) thuần Python | ✅ Unit-tested (bit-exact round-trip) |
| `tools/i_token_server.py` | Chạy trên 1 host chung (Unauthenticated) | HTTP Microservice (`GET /mint-i`) cấp token `"I"` dùng chung cho mọi account & mọi máy worker | ✅ Verified E2E |
| `tools/invite_lib.py :: fetch_i_token_remote()` | **Không** | Lấy token `"I"` qua HTTP thuần từ `i_token_server.py` (`CANVA_I_TOKEN_URL`) | ✅ Verified E2E |
| `tools/invite_lib.py :: assess_headless()` | **Không** (khi dùng `CANVA_I_TOKEN_URL`) | Bước 1: `POST /_ajax/requestriskscoring/assess` lấy `assessId` (`A == "B"`) | ✅ Verified E2E |
| `tools/invite_lib.py :: create_headless()` | **Không** (khi dùng `CANVA_I_TOKEN_URL`) | Bước 1 + Bước 2: Đồng bộ `(B1, B2, F_shared, I)` $\to$ `assess` $\to$ `invitations/create` (`A? == "A"`) | ✅ Verified E2E (`200 OK`) |
| `tools/invite_lib.py :: create()` | Có (CDP UI) | Đường fallback: mở dialog trong browser (intercept+abort) $\to$ POST HTTP | ✅ |
| `tools/invite_lib.py :: pending / delete / update_role` | **Không** | Quản lý lời mời qua HTTP thuần | ✅ |
| `tools/pure_http_invite.py` | **Không** (với `--i-token-url`) | CLI mời trực tiếp từ file cookie / Cookie header, hỗ trợ `--i-token-url` / `CANVA_I_TOKEN_URL` | ✅ Verified E2E |
| `tools/mint_b.py` / `tools/mint_f.py` | **Không** | CLI đúc / giải mã / kiểm tra token `"B"` và `"F"` | ✅ |
