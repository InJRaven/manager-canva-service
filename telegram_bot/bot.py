"""Dedicated Telegram Bot for VHPS Canva Service.

Connects to the Canva Microservice (:8080/v1) to automate invitations,
check stock, and track order fulfillment.
"""

from __future__ import annotations

import logging
import re
import sys

if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
import uuid
from typing import Final

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from canva_api import CanvaApiClient
from config import (
    ADMIN_TELEGRAM_IDS,
    CANVA_API_KEY,
    CANVA_API_URL,
    TELEGRAM_BOT_TOKEN,
)

# Logging configuration
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("canva_telegram_bot")

# Initialize Canva API Client
api_client = CanvaApiClient(base_url=CANVA_API_URL, api_key=CANVA_API_KEY)

# Conversation States
WAITING_EMAIL: Final = 1
WAITING_ORDER_CODE: Final = 2
WAITING_REINVITE_CODE: Final = 3

EMAIL_REGEX = re.compile(r"^[\w\.-]+@[\w\.-]+\.\w+$")


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """Standard customer action keyboard."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🚀 Mua / Nhận Lời Mời Canva Pro", callback_data="btn_buy")],
            [
                InlineKeyboardButton("🔍 Tra Cứu Đơn Hàng", callback_data="btn_check"),
                InlineKeyboardButton("🔄 Mời Lại", callback_data="btn_reinvite"),
            ],
            [
                InlineKeyboardButton("📦 Kiểm Tra Tồn Kho Ghế", callback_data="btn_stock"),
                InlineKeyboardButton("📖 Hướng Dẫn Vào Team", callback_data="btn_guide"),
            ],
        ]
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handler for /start command."""
    user = update.effective_user
    stock = await api_client.get_stock("canva_default")

    welcome_text = (
        f"Xin chào <b>{user.first_name}</b>! 👋\n\n"
        "Chào mừng bạn đến với hệ thống kích hoạt <b>Canva Pro Tự Động</b>.\n\n"
        f"🟢 <b>Trạng thái kho:</b> <code>{stock} ghế trống sẵn sàng</code>\n\n"
        "<i>Vui lòng chọn một tùy chọn bên dưới để bắt đầu:</i>"
    )

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            text=welcome_text,
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.message.reply_text(
            text=welcome_text,
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
    return ConversationHandler.END


async def button_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Route callback queries from inline buttons."""
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "btn_stock":
        stock = await api_client.get_stock("canva_default")
        text = (
            "📊 <b>TÌNH TRẠNG KHO GHẾ CANVA HIỆN TẠI</b>\n\n"
            f"• Ghế trống khả dụng: <b>{stock} ghế</b>\n"
            f"• Trạng thái hệ thống: <b>Hoạt động bình thường</b> ✅\n"
            "• Thời gian gửi thư mời: <b>2 - 5 giây</b>\n"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🚀 Nhận Lời Mời Ngay", callback_data="btn_buy")],
                [InlineKeyboardButton("« Quay lại", callback_data="btn_back")],
            ]
        )
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return ConversationHandler.END

    if data == "btn_guide":
        text = (
            "📖 <b>HƯỚNG DẪN THAM GIA ĐỘI CANVA PRO</b>\n\n"
            "1️⃣ <b>Nhập Email</b> đã đăng ký tài khoản Canva của bạn.\n"
            "2️⃣ Kiểm tra hộp thư đến (hoặc mục <b>Spam / Quảng cáo</b>) từ Canva.\n"
            "3️⃣ Bấm nút <b>'Tham gia đội' (Accept invitation)</b> trong email.\n"
            "4️⃣ Mở app hoặc web Canva, bấm đổi sang <b>Tên Đội Mới</b> ở góc trái trên cùng để kích hoạt các tính năng Pro!\n\n"
            "⚠️ <i>Lưu ý: Thư mời có hiệu lực trong 30 phút. Nếu chưa vào kịp, bạn có thể bấm 'Mời lại'.</i>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("« Quay lại", callback_data="btn_back")]])
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return ConversationHandler.END

    if data == "btn_buy":
        stock = await api_client.get_stock("canva_default")
        if stock <= 0:
            await query.edit_message_text(
                text="❌ <b>Hiện tại hệ thống đang tạm hết ghế trống khả dụng!</b>\nVui lòng quay lại sau ít phút khi admin bổ sung thêm đội mới.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Quay lại", callback_data="btn_back")]]),
            )
            return ConversationHandler.END

        await query.edit_message_text(
            text=(
                "✍️ <b>NHẬP EMAIL TÀI KHOẢN CANVA CỦA BẠN</b>\n\n"
                "Vui lòng gửi địa chỉ email nhận thư mời Canva vào chat này.\n"
                "<i>(Ví dụ: nguyenvana@gmail.com)</i>\n\n"
                "Gõ <code>/cancel</code> nếu bạn muốn hủy bỏ."
            ),
            parse_mode=ParseMode.HTML,
        )
        return WAITING_EMAIL

    if data == "btn_check":
        await query.edit_message_text(
            text=(
                "🔍 <b>TRA CỨU TIẾN ĐỘ ĐƠN HÀNG CANVA</b>\n\n"
                "Vui lòng gửi <b>Mã đơn hàng</b> (ví dụ: <code>TG_123456</code> hoặc <code>DH_TEST_02</code>):\n\n"
                "Gõ <code>/cancel</code> nếu bạn muốn hủy bỏ."
            ),
            parse_mode=ParseMode.HTML,
        )
        return WAITING_ORDER_CODE

    if data == "btn_reinvite":
        await query.edit_message_text(
            text=(
                "🔄 <b>YÊU CẦU GỬI LẠI THƯ MỜI CANVA</b>\n\n"
                "Vui lòng gửi <b>Mã đơn hàng</b> cần gửi lại thư mời:\n\n"
                "Gõ <code>/cancel</code> nếu bạn muốn hủy bỏ."
            ),
            parse_mode=ParseMode.HTML,
        )
        return WAITING_REINVITE_CODE

    if data == "btn_back":
        return await start_command(update, context)

    return ConversationHandler.END


async def handle_email_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Process email sent by customer to create invite."""
    email_text = update.message.text.strip().lower()

    if not EMAIL_REGEX.match(email_text):
        await update.message.reply_text(
            "⚠️ <b>Email không đúng định dạng!</b>\nVui lòng nhập lại địa chỉ email hợp lệ (ví dụ: <code>tenban@gmail.com</code>):",
            parse_mode=ParseMode.HTML,
        )
        return WAITING_EMAIL

    order_code = f"TG_{uuid.uuid4().hex[:8].upper()}"
    status_msg = await update.message.reply_text(
        f"⏳ Đang xử lý đơn <code>{order_code}</code> và gửi thư mời Canva cho <b>{email_text}</b>...",
        parse_mode=ParseMode.HTML,
    )

    res = await api_client.create_invite(order_code=order_code, email=email_text)

    if res.get("success"):
        success_text = (
            "🎉 <b>GỬI LỜI MỜI CANVA THÀNH CÔNG!</b>\n\n"
            f"• <b>Mã đơn hàng:</b> <code>{order_code}</code>\n"
            f"• <b>Email nhận:</b> <code>{email_text}</code>\n"
            "• <b>Trạng thái:</b> Đã gửi thư mời vào hộp thư ✉️\n\n"
            "👉 <b>Các bước tiếp theo:</b>\n"
            "1. Mở hòm thư email của bạn (kiểm tra cả mục <b>Spam</b>).\n"
            "2. Bấm <b>'Accept Invitation' (Chấp nhận lời mời)</b>.\n"
            "3. Chuyển sang đội mới trên Canva để tận hưởng gói Pro!\n\n"
            "<i>(Bạn có thể lưu mã đơn hàng để tra cứu tiến độ bất cứ lúc nào)</i>"
        )
        await status_msg.edit_text(
            text=success_text,
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
    else:
        err = res.get("error", "Lỗi không xác định")
        if "already_member" in str(err):
            err_msg = "Email này hiện đã là thành viên trong một đội Canva khác hoặc đã có trong đội."
        elif "email_active" in str(err):
            err_msg = "Email này đang có một thư mời chờ kích hoạt chưa hết hạn."
        else:
            err_msg = f"Chi tiết: {err}"

        fail_text = (
            "❌ <b>Không thể gửi lời mời vào lúc này!</b>\n\n"
            f"{err_msg}\n\n"
            "Vui lòng thử lại với email khác hoặc liên hệ Admin."
        )
        await status_msg.edit_text(
            text=fail_text,
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )

    return ConversationHandler.END


async def handle_order_code_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Lookup order status."""
    order_code = update.message.text.strip().upper()
    res = await api_client.get_invite(order_code)

    if not res.get("success"):
        await update.message.reply_text(
            f"❌ <b>Không tìm thấy đơn hàng:</b> <code>{order_code}</code>\nVui lòng kiểm tra lại mã đơn.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
        return ConversationHandler.END

    data = res["data"]
    status = data.get("status")
    status_label = {
        "invited": "✉️ Đã gửi thư mời (Chờ khách chấp nhận)",
        "joined": "✅ ĐÃ THAM GIA ĐỘI THÀNH CÔNG",
        "queued": "⏳ Đang chuẩn bị gửi thư mời",
        "failed": "❌ Thất bại / Lỗi",
        "expired": "⏱️ Đã hết hạn (Chưa bấm chấp nhận)",
        "cancelled": "🚫 Đã hủy đơn",
    }.get(status, status)

    joined_time = data.get("reservation", {}).get("hold_deadline_at") or "-"
    detail_text = (
        f"📦 <b>THÔNG TIN ĐƠN HÀNG: {order_code}</b>\n\n"
        f"• <b>Email khách:</b> <code>{data.get('email')}</code>\n"
        f"• <b>Trạng thái:</b> <b>{status_label}</b>\n"
        f"• <b>Lần gửi:</b> Lần {data.get('attempt', 1)}/3\n"
        f"• <b>Thời gian vào:</b> {data.get('reservation', {}).get('hold_deadline_at') or 'Chưa xác nhận'}\n"
    )

    kb = []
    if status in ("expired", "failed"):
        kb.append([InlineKeyboardButton("🔄 Gửi lại thư mời", callback_data=f"reinv_{order_code}")])
    kb.append([InlineKeyboardButton("« Quay lại Menu", callback_data="btn_back")])

    await update.message.reply_text(
        text=detail_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb),
    )
    return ConversationHandler.END


async def handle_reinvite_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Trigger reinvite by order code."""
    order_code = update.message.text.strip().upper()
    status_msg = await update.message.reply_text(f"⏳ Đang gửi lại thư mời cho đơn <code>{order_code}</code>...", parse_mode=ParseMode.HTML)

    res = await api_client.reinvite(order_code)
    if res.get("success"):
        await status_msg.edit_text(
            f"✅ <b>Đã gửi lại thư mời thành công cho đơn:</b> <code>{order_code}</code>!\nVui lòng kiểm tra hòm thư của bạn.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
    else:
        await status_msg.edit_text(
            f"❌ <b>Không thể gửi lại:</b> {res.get('error')}",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
    return ConversationHandler.END


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin exclusive management dashboard."""
    user_id = update.effective_user.id
    if ADMIN_TELEGRAM_IDS and user_id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text("⛔ Bạn không có quyền truy cập lệnh Admin này.")
        return

    teams = await api_client.get_teams()
    total_cap = sum(t.get("capacity") or 0 for t in teams)
    total_free = sum(t.get("free_seats") or 0 for t in teams)
    total_mem = sum(t.get("members_count") or 0 for t in teams)

    lines = [
        "👑 <b>BẢNG QUẢN TRỊ ĐA TEAM CANVA</b>\n",
        f"• <b>Tổng số đội:</b> {len(teams)} đội",
        f"• <b>Tổng ghế:</b> {total_cap} ghế",
        f"• <b>Đang dùng:</b> {total_mem} thành viên",
        f"• <b>Ghế trống khả dụng:</b> <b>{total_free} ghế</b>\n",
        "<b>Chi tiết từng đội:</b>",
    ]

    for t in teams:
        name = t.get("team_name") or t.get("external_team_id")
        cap = t.get("capacity") or 0
        mem = t.get("members_count") or 0
        free = t.get("free_seats") or 0
        lines.append(f"• <b>{name}</b>: {mem}/{cap} dùng (còn <b>{free}</b> trống)")

    lines.append("\n<i>Admin Dashboard Web: http://127.0.0.1:8081/admin</i>")

    await update.message.reply_text(
        text="\n".join(lines),
        parse_mode=ParseMode.HTML,
    )


async def cancel_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel any active conversation."""
    await update.message.reply_text(
        "Đã hủy thao tác.",
        reply_markup=main_menu_keyboard(),
    )
    return ConversationHandler.END


def run_bot() -> None:
    """Build and run the Telegram bot."""
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        print("\n" + "=" * 70)
        print("❌ LỖI: Chưa cấu hình TELEGRAM_BOT_TOKEN!")
        print("Vui lòng mở file telegram_bot/.env và điền Token bot từ @BotFather.")
        print("Xem hướng dẫn chi tiết trong file telegram_bot/README.md.")
        print("=" * 70 + "\n")
        return

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[
            CommandHandler("start", start_command),
            CallbackQueryHandler(button_callback_router),
        ],
        states={
            WAITING_EMAIL: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_email_input),
            ],
            WAITING_ORDER_CODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_order_code_input),
            ],
            WAITING_REINVITE_CODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_reinvite_input),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_conversation),
            CommandHandler("start", start_command),
            CallbackQueryHandler(start_command, pattern="^btn_back$"),
        ],
    )

    app.add_handler(conv_handler)
    app.add_handler(CommandHandler("admin", admin_command))

    print("\n" + "=" * 60)
    print("🤖 BOT TELEGRAM CANVA SERVICE ĐÃ KHỞI ĐỘNG THÀNH CÔNG!")
    print(f"🔗 Kết nối API Canva tại: {CANVA_API_URL}")
    print("Bấm Ctrl + C để dừng bot.")
    print("=" * 60 + "\n")

    app.run_polling()


if __name__ == "__main__":
    run_bot()
