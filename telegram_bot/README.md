# 🤖 VHPS Canva Dedicated Telegram Bot

Bộ khung mã nguồn hoàn chỉnh dành cho **Bot Telegram chuyên biệt quản lý và tự động hóa Canva Pro**, kết nối trực tiếp với **Canva Microservice (`:8080/v1`)**.

---

## 🚀 Hướng Dẫn Cài Đặt & Khởi Động (3 Bước Nhanh)

### Bước 1: Tạo Bot Telegram mới trên @BotFather (Mất 1 phút)
1. Mở ứng dụng Telegram, tìm kiếm **`@BotFather`** (có tích xanh).
2. Gõ lệnh: `/newbot`
3. Nhập **Tên hiển thị** cho Bot (ví dụ: `VietHaShop Canva Pro`).
4. Nhập **Username** cho Bot (kết thúc bằng chữ `bot`, ví dụ: `viethashop_canva_bot`).
5. **@BotFather** sẽ trả về một chuỗi **HTTP API Token**, dạng như:
   ```text
   7123456789:AAFlkd8391jksd9213_kdls021
   ```

### Bước 2: Điền Token vào file `.env`
Mở file **`telegram_bot/.env`** và điền token của bạn:
```env
TELEGRAM_BOT_TOKEN=7123456789:AAFlkd8391jksd9213_kdls021
CANVA_API_URL=http://127.0.0.1:8080/v1
CANVA_API_KEY=6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72
ADMIN_TELEGRAM_IDS=123456789
```
> *(Mẹo: Để lấy số ID Telegram của bạn cho mục `ADMIN_TELEGRAM_IDS`, hãy chat `/start` với bot **`@userinfobot`**)*.

### Bước 3: Chạy Bot
* **Cách 1 (Nhanh nhất trên Windows)**: Nhấp đúp chuột vào file **`run_bot.bat`**.
* **Cách 2 (Bằng dòng lệnh)**:
  ```powershell
  .\.venv\Scripts\python.exe telegram_bot/bot.py
  ```

---

## 🌟 Các Tính Năng Đã Tích Hợp Sẵn Trong Bot

### 1. Dành Cho Khách Hàng:
* **`/start`**: Hiển thị lời chào, số ghế trống thời gian thực và Menu nút bấm tiện lợi.
* **🚀 Mua / Nhận Lời Mời**: Khách chỉ cần gửi email $\rightarrow$ Bot tự động gọi API Canva $\rightarrow$ Canva Worker bốc team còn ghế và gửi thư mời trong **2 - 5 giây**!
* **🔍 Tra Cứu Đơn Hàng**: Nhập mã đơn hàng để kiểm tra khách đã chấp nhận lời mời vào đội hay chưa.
* **🔄 Yêu Cầu Mời Lại**: Nếu khách làm thất lạc thư mời hoặc thư hết hạn sau 30 phút.
* **📦 Kiểm Tra Tồn Kho Ghế**: Xem hệ thống còn bao nhiêu ghế trống khả dụng.

### 2. Dành Cho Admin:
* **`/admin`**: Bảng điều khiển quản trị viên:
  * Thống kê tổng số đội, tổng ghế, số ghế trống.
  * Danh sách chi tiết từng đội Canva con kèm tỷ lệ sử dụng ghế.

