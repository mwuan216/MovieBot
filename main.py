import sys
import os
import re
import glob
import time
import html
import shutil
import subprocess
import asyncio
from urllib.parse import urlparse

if sys.platform.startswith("win"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

import pyrogram.utils
# Vá lỗi giới hạn 32-bit peer ID của Pyrogram để hỗ trợ đầy đủ Channel/Supergroup 64-bit hiện đại
pyrogram.utils.MIN_CHANNEL_ID = -1009999999999
pyrogram.utils.MIN_CHAT_ID = -999999999999

from pyrogram import Client, filters, idle
from pyrogram.enums import ParseMode
from pyrogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton
)

import config
import db
from sniffer import sniff_video_streams
from downloader import (
    download_stream,
    make_progress_bar,
    format_time,
    format_duration,
    format_bytes,
    DownloadCancelledException,
    get_video_metadata,
    generate_thumbnail,
    download_remote_poster,
    clean_and_tag_title,
    trim_video,
    convert_to_mp3
)

try:
    import psutil
except ImportError:
    psutil = None

# Khởi tạo database
db.init_db()

# Dual-Engine:
# 1. bot: Telegram Bot tạo từ BotFather (xử lý giao diện nhóm, nhận click nút Inline Button [ 🛑 Hủy ] trực tiếp)
# 2. user: Userbot MTProto (tải tốc độ cao và upload trực tiếp file 2GB vào Saved Messages 'me')
bot = Client(
    "my_bot_ui",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    parse_mode=ParseMode.HTML
)

user = Client(
    "my_movie_vault",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    parse_mode=ParseMode.HTML,
    workers=10
)

CONTROL_CHATS = [-1004495574377, config.CONTROL_GROUP_ID]
ALLOWED_GROUP_FILTER = filters.chat(CONTROL_CHATS) & ~filters.bot


class DownloadJob:
    """Đại diện cho một tác vụ tải phim trong hàng đợi"""
    def __init__(self, job_id: int, chat_id: int, status_msg: Message, stream_info: dict,
                 quality: str = None, page_title: str = None, page_url: str = None,
                 thumb_url: str = None, is_audio_only: bool = False,
                 trim_start: str = None, trim_end: str = None):
        self.job_id = job_id
        self.chat_id = chat_id
        self.status_msg = status_msg
        self.stream_info = stream_info
        self.quality = quality
        self.page_title = page_title or "Video"
        self.page_url = page_url
        self.thumb_url = thumb_url
        self.is_audio_only = is_audio_only
        self.trim_start = trim_start
        self.trim_end = trim_end
        self.created_at = time.time()
        self.download_started_at = None
        self.download_ended_at = None
        self.upload_started_at = None
        self.completed_at = None
        self.cancel_flag = False
        self.state = "QUEUED"  # QUEUED, DOWNLOADING, WAITING_UPLOAD, UPLOADING, COMPLETED, CANCELLED, ERROR
        self.file_paths = []
        self.thumb_path = ""
        self.file_prefix = f"{'aud' if is_audio_only else 'vid'}_job_{job_id}_{int(time.time())}"
        self.async_task: asyncio.Task = None

    def is_cancelled(self) -> bool:
        return self.cancel_flag

    def cancel(self):
        self.cancel_flag = True
        self.state = "CANCELLED"
        if self.async_task and not self.async_task.done():
            self.async_task.cancel()


# Cấu hình đa luồng thông minh:
# Cho phép tối đa 2 job tải về (Download) song song cùng lúc để tránh nghẽn khi gặp server chậm (1-2 MB/s).
# Khóa UPLOAD_LOCK đảm bảo xử lý FFmpeg và Upload vào Saved Messages diễn ra tuần tự (1 job / thời điểm).
MAX_CONCURRENT_DOWNLOADS = 2
MIN_FREE_DISK_GB = 4.0  # Phanh an toàn đĩa: Nếu ổ cứng còn dưới 4.0 GB thì tạm dừng mở thêm job song song

UPLOAD_LOCK = asyncio.Lock()
JOB_COUNTER = 0
JOB_QUEUE = asyncio.Queue()
ACTIVE_JOBS: dict[int, DownloadJob] = {}  # job_id -> DownloadJob (đang tải hoặc chờ upload)
ALL_JOBS: dict[int, DownloadJob] = {}     # job_id -> DownloadJob (bao gồm cả trong hàng đợi)
SNIFFED_TASKS = {}        # chat_id -> latest sniffed dict
SNIFFED_TASKS_BY_MSG = {} # msg_id -> sniffed dict
BOT_START_TIME = time.time()


def get_job_cancel_markup(job_id: int) -> InlineKeyboardMarkup:
    """Tạo nút bấm Inline hủy trực tiếp dưới tin nhắn tiến trình"""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🛑 Hủy Job #{job_id}", callback_data=f"cancel_{job_id}")]
    ])


def build_reply_keyboard() -> ReplyKeyboardMarkup:
    """Bàn phím Reply Keyboard bổ trợ ở đáy màn hình"""
    return ReplyKeyboardMarkup([
        [KeyboardButton("📊 Trạng thái"), KeyboardButton("📋 Hàng đợi")],
        [KeyboardButton("🛑 Hủy tất cả"), KeyboardButton("🧹 Dọn rác")],
        [KeyboardButton("🎯 Nơi lưu"), KeyboardButton("🍪 Cookies")],
        [KeyboardButton("⚙️ Nguồn Referer"), KeyboardButton("❓ Trợ giúp")]
    ], resize_keyboard=True)


class UploadTracker:
    def __init__(self, message: Message, job_id: int, cancel_check=None):
        self.message = message
        self.job_id = job_id
        self.last_update = 0.0
        self.last_bytes = 0
        self.cancel_check = cancel_check
        self.start_time = time.time()

    async def callback(self, current, total):
        if self.cancel_check and self.cancel_check():
            raise asyncio.CancelledError()

        now = time.time()
        if now - self.last_update < 3.0 and current != total:
            return

        dt = now - self.last_update if self.last_update > 0 else (now - self.start_time)
        db_bytes = current - self.last_bytes if self.last_update > 0 else current
        speed = (db_bytes / dt) if dt > 0 else 0
        speed_mb = speed / (1024 * 1024)

        self.last_update = now
        self.last_bytes = current

        percent = (current / total * 100) if total > 0 else 0.0
        bar = make_progress_bar(percent)
        cur_mb = current / (1024 * 1024)
        tot_mb = total / (1024 * 1024)

        rem_bytes = max(0, total - current)
        eta_sec = (rem_bytes / speed) if speed > 0 else 0
        eta_str = format_time(eta_sec)

        cancel_markup = get_job_cancel_markup(self.job_id)

        try:
            await self.message.edit_text(
                f"📤 <b>[Job #{self.job_id}] Đang tải lên Saved Messages...</b>\n"
                f"<code>{bar}</code>\n"
                f"📊 Đã gửi: <code>{cur_mb:.1f} MB</code> / <code>{tot_mb:.1f} MB</code>\n"
                f"⚡ Tốc độ: <code>{speed_mb:.2f} MB/s</code> | ⏱ Còn lại: <code>{eta_str}</code>\n"
                f"👉 Bấm nút bên dưới để hủy ngay tác vụ này.",
                reply_markup=cancel_markup
            )
        except Exception:
            pass


async def cancel_specific_job(message: Message, job_id: int):
    """Hủy một tác vụ cụ thể dựa trên ID"""
    job = ALL_JOBS.get(job_id)
    if not job or job.is_cancelled():
        if message:
            await message.reply_text(f"ℹ️ <b>[Job #{job_id}]</b> không tồn tại hoặc đã hoàn tất/hủy trước đó.")
        return

    job.cancel()
    if job.state == "QUEUED":
        try:
            await job.status_msg.edit_text(
                f"🛑 <b>[Job #{job.job_id}] Đã xóa khỏi hàng đợi thành công!</b>\n"
                f"🎬 <b>{html.escape(job.page_title[:50])}</b>",
                reply_markup=None
            )
        except Exception:
            pass

    ACTIVE_JOBS.pop(job_id, None)
    if message:
        await message.reply_text(
            f"🛑 <b>Đã hủy thành công [Job #{job_id}]!</b>\n"
            f"🎬 <b>{html.escape(job.page_title[:50])}</b>"
        )


async def stop_or_cancel_all(message: Message):
    """Dừng toàn bộ các tác vụ đang tải và trong hàng đợi"""
    jobs_to_cancel = [j for j in list(ALL_JOBS.values()) if not j.is_cancelled()]
    stopped_count = len(jobs_to_cancel)

    for j in jobs_to_cancel:
        j.cancel()
        if j.state == "QUEUED":
            try:
                await j.status_msg.edit_text(
                    f"🛑 <b>[Job #{j.job_id}] Đã xóa khỏi hàng đợi.</b>\n"
                    f"🎬 <b>{html.escape(j.page_title[:50])}</b>",
                    reply_markup=None
                )
            except Exception:
                pass

    ACTIVE_JOBS.clear()
    if stopped_count > 0:
        await message.reply_text(f"🛑 <b>Đã hủy toàn bộ {stopped_count} tác vụ đang tải và trong hàng đợi!</b>")
    else:
        await message.reply_text("ℹ️ Không có tác vụ hay hàng đợi nào đang hoạt động.")


async def send_queue_status(message: Message):
    """Hiển thị danh sách hàng đợi với các nút bấm Inline hủy tương ứng"""
    lines = ["📋 <b>DANH SÁCH HÀNG ĐỢI TẢI PHIM</b>\n──────────────────────"]
    btn_rows = []

    active_list = [j for j in ACTIVE_JOBS.values() if not j.is_cancelled() and j.state != "COMPLETED"]
    if active_list:
        lines.append(f"⚡ <b>Đang tải song song ({len(active_list)}/{MAX_CONCURRENT_DOWNLOADS} slot):</b>")
        for aj in active_list:
            q_str = f" ({aj.quality}p)" if aj.quality else " (Gốc)"
            state_badge = "📥 Tải về" if aj.state == "DOWNLOADING" else ("⏳ Đợi Upload" if aj.state == "WAITING_UPLOAD" else ("📤 Đang gửi" if aj.state == "UPLOADING" else aj.state))
            lines.append(f"▶️ <b>[Job #{aj.job_id}]</b> <code>{html.escape(aj.page_title[:38])}</code>{q_str}")
            lines.append(f"   ↳ Trạng thái: <code>{state_badge}</code>")
            btn_rows.append([InlineKeyboardButton(f"🛑 Hủy Job #{aj.job_id}", callback_data=f"cancel_{aj.job_id}")])
        lines.append("")

    queued_jobs = [j for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled()]
    if queued_jobs:
        lines.append(f"⏳ <b>Đang chờ xử lý ({len(queued_jobs)} tác vụ):</b>")
        for q_idx, qj in enumerate(queued_jobs, start=1):
            q_str = f" ({qj.quality}p)" if qj.quality else " (Gốc)"
            lines.append(f"<b>{q_idx}. [Job #{qj.job_id}]</b> <code>{html.escape(qj.page_title[:35])}</code>{q_str}")
            btn_rows.append([InlineKeyboardButton(f"🛑 Hủy Job #{qj.job_id} (Chờ)", callback_data=f"cancel_{qj.job_id}")])
    elif not active_list:
        lines.append("ℹ️ Hiện tại không có tác vụ nào đang tải hoặc chờ.")
        lines.append("💡 Hãy gửi link video/phim để bắt đầu tải!")

    if active_list or queued_jobs:
        btn_rows.append([InlineKeyboardButton("🛑 Hủy tất cả", callback_data="cancel_all")])

    markup = InlineKeyboardMarkup(btn_rows) if btn_rows else None
    await message.reply_text("\n".join(lines), reply_markup=markup)


# ==================== CALLBACK QUERY HANDLERS (INLINE BUTTONS) ====================

@bot.on_callback_query(filters.regex(r"^cancel_(\d+)$"))
async def cb_cancel_job(client: Client, query: CallbackQuery):
    job_id = int(query.matches[0].group(1))
    job = ALL_JOBS.get(job_id)
    if not job or job.is_cancelled():
        await query.answer(f"ℹ️ Job #{job_id} không tồn tại hoặc đã hoàn tất/hủy trước đó.", show_alert=True)
        return

    await query.answer(f"🛑 Đang hủy Job #{job_id}...", show_alert=False)
    await cancel_specific_job(query.message, job_id)


@bot.on_callback_query(filters.regex(r"^cancel_all$"))
async def cb_cancel_all(client: Client, query: CallbackQuery):
    await query.answer("🛑 Đang hủy toàn bộ tác vụ...", show_alert=False)
    await stop_or_cancel_all(query.message)


@bot.on_callback_query(filters.regex(r"^cmd_queue$"))
async def cb_cmd_queue(client: Client, query: CallbackQuery):
    await query.answer()
    await send_queue_status(query.message)


@bot.on_callback_query(filters.regex(r"^dl_(\d+)(?:_(\w+))?$"))
async def cb_download_stream(client: Client, query: CallbackQuery):
    idx_str = query.matches[0].group(1)
    quality_str = query.matches[0].group(2)
    idx = int(idx_str) - 1

    task = SNIFFED_TASKS_BY_MSG.get(query.message.id) or SNIFFED_TASKS.get(query.message.chat.id)
    if not task:
        await query.answer("⚠️ Phiên quét đã hết hạn. Hãy gửi lại link video.", show_alert=True)
        return

    streams = task.get("streams", [])
    if idx < 0 or idx >= len(streams):
        await query.answer("❌ Luồng không hợp lệ.", show_alert=True)
        return

    await query.answer("⏳ Đã thêm vào hàng đợi!", show_alert=False)
    selected = streams[idx]
    is_audio_only = (quality_str and quality_str.lower() == "mp3")
    quality = None
    if not is_audio_only and quality_str and quality_str.lower() != "best":
        quality = quality_str.lower().replace("p", "").strip()

    await enqueue_download_job(bot, query.message, task, selected, idx, quality=quality, is_audio_only=is_audio_only)


# ==================== MESSAGE COMMAND HANDLERS ====================

@bot.on_message(filters.command("id"))
async def cmd_get_id(client: Client, message: Message):
    await message.reply_text(
        f"🏷 <b>Thông tin Chat ID:</b>\n<code>{message.chat.id}</code>",
        reply_markup=build_reply_keyboard()
    )


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["start", "help", "menu"]) | filters.regex(r"^❓ Trợ giúp$")))
async def cmd_help(client: Client, message: Message):
    help_text = (
        "🎬 <b>BOT DOWNLOAD VIDEO TELEGRAM PRO (DUAL-ENGINE)</b> 🚀\n"
        "──────────────────────\n"
        "💡 <b>Tính năng mới nâng cấp:</b>\n"
        "1️⃣ <b>Tải song song 2 luồng:</b> Tối ưu tốc độ, chống nghẽn đĩa và upload tuần tự.\n"
        "2️⃣ <b>Poster xịn & Hashtags:</b> Tự động lấy poster bìa gốc làm thumbnail, lọc sạch tiêu đề và gắn #Hashtag tìm kiếm.\n"
        "3️⃣ <b>Tách Audio MP3:</b> Bấm nút <code>🎵 MP3</code> dưới luồng để chỉ tải âm thanh 192k.\n"
        "4️⃣ <b>Cắt đoạn video:</b> Cú pháp <code>/get 1 720p 00:01:00 00:05:00</code> để cắt đúng phân đoạn.\n"
        "5️⃣ <b>Tùy chọn nơi lưu:</b> Lưu vào Saved Messages hoặc Kênh riêng với <code>/dest</code>.\n"
        "6️⃣ <b>Tăng tốc Aria2c:</b> Tải đa luồng phân đoạn bứt phá băng thông.\n"
        "7️⃣ <b>Kho Cookie Vault:</b> Gửi file <code>cookies.txt</code> hoặc lệnh <code>/set_cookie</code> để vượt rào.\n"
        "──────────────────────\n"
        "🛠 <b>Lệnh nhanh:</b>\n"
        "📋 <code>/queue</code> — Xem tiến trình và hàng đợi\n"
        "🎯 <code>/dest [id|me]</code> — Cài đặt nơi lưu video\n"
        "🍪 <code>/cookies</code> — Quản lý kho Cookie\n"
        "🛑 <code>/cancel_1</code> — Hủy Job #1 (hoặc bấm nút dưới tin nhắn)\n"
        "🛑 <code>/cancel_all</code> — Hủy toàn bộ hàng đợi\n"
        "📊 <code>/status</code> — Thống kê VPS & Ổ cứng\n"
        "🧹 <code>/clean</code> — Dọn file tạm\n"
        "⚙️ <code>/source</code> — Quản lý Referer chống chặn\n"
        "🧠 <code>/anti &lt;prompt&gt;</code> — Ra lệnh cho Antigravity AI code trực tiếp trên VPS\n"
    )
    await message.reply_text(help_text, reply_markup=build_reply_keyboard())


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["dest", "destination"]) | filters.regex(r"^🎯 Nơi lưu$")))
async def cmd_dest(client: Client, message: Message):
    cmd_parts = message.text.strip().split() if message.text else []
    if len(cmd_parts) >= 2 and not message.text.startswith("🎯"):
        new_dest = cmd_parts[1].strip()
        db.set_upload_destination(new_dest)
        dest_label = "Saved Messages ('me')" if new_dest == "me" else f"ID: <code>{new_dest}</code>"
        await message.reply_text(
            f"✅ <b>Đã cập nhật nơi lưu video:</b> {dest_label}\n"
            f"💡 Tất cả các file tải tiếp theo sẽ được tự động gửi tới địa chỉ này.",
            reply_markup=build_reply_keyboard()
        )
        return

    cur_dest = db.get_upload_destination()
    dest_label = "Saved Messages ('me')" if cur_dest == "me" else f"Kênh/Chat ID: <code>{cur_dest}</code>"
    await message.reply_text(
        f"🎯 <b>NƠI LƯU TRỮ HIỆN TẠI:</b> {dest_label}\n"
        f"──────────────────────\n"
        f"💡 <b>Cách đổi nơi lưu:</b>\n"
        f"• Lưu vào Saved Messages: <code>/dest me</code>\n"
        f"• Lưu vào Kênh riêng: <code>/dest -100xxxxxxxxxx</code>\n\n"
        f"<i>(Lưu ý: Userbot của bạn phải là thành viên/admin của kênh đích để có quyền đăng bài)</i>",
        reply_markup=build_reply_keyboard()
    )


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["cookie", "cookies"]) | filters.regex(r"^🍪 Cookies$")))
async def cmd_cookies(client: Client, message: Message):
    cookies_path = os.path.join(config.BASE_DIR, "cookies.txt")
    if os.path.exists(cookies_path) and os.path.getsize(cookies_path) > 0:
        sz = os.path.getsize(cookies_path)
        mtime = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(cookies_path)))
        with open(cookies_path, "r", encoding="utf-8", errors="ignore") as f:
            valid_lines = [l for l in f if l.strip() and not l.startswith("#")]
        await message.reply_text(
            f"🍪 <b>KHO COOKIE (COOKIE VAULT)</b>\n"
            f"──────────────────────\n"
            f"🟢 <b>Trạng thái:</b> Đã kích hoạt (<b>{len(valid_lines)} cookies</b>)\n"
            f"📦 <b>Dung lượng:</b> <code>{sz / 1024:.1f} KB</code>\n"
            f"🕒 <b>Cập nhật lần cuối:</b> <code>{mtime}</code>\n"
            f"──────────────────────\n"
            f"💡 Gửi file <code>cookies.txt</code> hoặc dùng <code>/set_cookie &lt;nội_dung&gt;</code> để nạp lại cookie mới.",
            reply_markup=build_reply_keyboard()
        )
    else:
        await message.reply_text(
            f"🍪 <b>KHO COOKIE (COOKIE VAULT)</b>\n"
            f"──────────────────────\n"
            f"⚪ <b>Trạng thái:</b> Chưa có file cookie\n\n"
            f"💡 <b>Cách nạp cookie:</b>\n"
            f"1. Gửi trực tiếp file <code>cookies.txt</code> (định dạng Netscape) vào nhóm này.\n"
            f"2. Hoặc gửi lệnh <code>/set_cookie &lt;nội dung cookie&gt;</code>.",
            reply_markup=build_reply_keyboard()
        )


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command("set_cookie"))
async def cmd_set_cookie(client: Client, message: Message):
    raw_text = message.text[len("/set_cookie"):].strip()
    if not raw_text:
        await message.reply_text("💡 Cú pháp: <code>/set_cookie &lt;dán chuỗi cookie hoặc Netscape text&gt;</code>")
        return
    cookies_path = os.path.join(config.BASE_DIR, "cookies.txt")
    with open(cookies_path, "w", encoding="utf-8") as f:
        f.write(raw_text)
    await message.reply_text("✅ <b>Đã lưu thành công vào cookies.txt!</b>\nBot sẽ tự động dùng cookie này để vượt tường bảo vệ.")


@bot.on_message(ALLOWED_GROUP_FILTER & filters.document)
async def handle_document_file(client: Client, message: Message):
    if message.document and message.document.file_name and message.document.file_name.lower().endswith("cookies.txt"):
        cookies_path = os.path.join(config.BASE_DIR, "cookies.txt")
        status = await message.reply_text("⏳ Đang tải và nạp file cookie...")
        try:
            await bot.download_media(message.document, file_name=cookies_path)
            await status.edit_text("✅ <b>Đã nạp thành công file cookies.txt!</b>\nKho Cookie Vault đã được cập nhật.")
        except Exception as e:
            await status.edit_text(f"❌ Nạp cookie thất bại: <code>{html.escape(str(e))}</code>")


ANTIGRAVITY_LOCK = asyncio.Lock()
AGY_PATH = r"C:\Users\Administrator\.gemini\bin\agy.exe"


def sync_gemini_creds():
    """Đảm bảo token và cấu hình OAuth từ Administrator được đồng bộ sang LocalSystem systemprofile"""
    src = r"C:\Users\Administrator\.gemini"
    dst = r"C:\Windows\system32\config\systemprofile\.gemini"
    if os.path.exists(src):
        os.makedirs(dst, exist_ok=True)
        for fname in ["oauth_creds.json", "google_accounts.json", "projects.json", "installation_id"]:
            s_file = os.path.join(src, fname)
            d_file = os.path.join(dst, fname)
            if os.path.exists(s_file):
                try:
                    shutil.copy2(s_file, d_file)
                except Exception:
                    pass


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command(["anti", "antigravity"]))
async def cmd_antigravity(client: Client, message: Message):
    """
    Kích hoạt Google Antigravity Agentic AI trực tiếp từ Telegram:
    Nhận prompt -> Tự động đọc codebase, viết code, sửa lỗi -> Kiểm tra cú pháp -> Tự động khởi động lại bot.
    """
    if len(message.command) < 2:
        await message.reply_text(
            "🧠 <b>ANTIGRAVITY AI CODING ASSISTANT</b> 🚀\n"
            "──────────────────────\n"
            "💡 <b>Tính năng:</b> Ra lệnh cho Antigravity AI tự động đọc codebase, lập trình tính năng mới, sửa lỗi và cập nhật trực tiếp trên VPS!\n\n"
            "📝 <b>Cú pháp:</b>\n"
            "<code>/anti &lt;yêu cầu nâng cấp / sửa lỗi / thay đổi tính năng&gt;</code>\n\n"
            "🔍 <b>Ví dụ:</b>\n"
            "• <code>/anti Thêm lệnh /ping để kiểm tra độ trễ bot</code>\n"
            "• <code>/anti Sửa bộ lọc tiêu đề để thêm các tag mới</code>\n"
            "• <code>/anti Thêm thông tin CPU vào tin nhắn hoàn thành</code>",
            reply_markup=build_reply_keyboard()
        )
        return

    if not os.path.exists(AGY_PATH):
        await message.reply_text("❌ Không tìm thấy công cụ Antigravity CLI (agy.exe) tại đường dẫn hệ thống VPS.")
        return

    if ANTIGRAVITY_LOCK.locked():
        await message.reply_text("⏳ Antigravity đang xử lý một tác vụ lập trình khác. Vui lòng chờ phiên hiện tại hoàn thành!")
        return

    prompt = message.text.split(None, 1)[1].strip()

    status_msg = await message.reply_text(
        f"🤖 <b>[Antigravity AI Coder] Đã tiếp nhận yêu cầu!</b>\n"
        f"📝 <b>Yêu cầu:</b> <code>{html.escape(prompt[:250])}</code>\n\n"
        f"⏳ Antigravity đang phân tích codebase, đọc tài liệu và tiến hành cập nhật mã nguồn trên VPS..."
    )

    async with ANTIGRAVITY_LOCK:
        start_time = time.time()
        try:
            # Đồng bộ credential giữa Administrator và LocalSystem
            sync_gemini_creds()

            # Thiết lập môi trường chạy đầy đủ tài khoản Administrator
            admin_env = os.environ.copy()
            admin_env["USERPROFILE"] = r"C:\Users\Administrator"
            admin_env["HOME"] = r"C:\Users\Administrator"
            admin_env["HOMEPATH"] = r"\Users\Administrator"
            admin_env["HOMEDRIVE"] = "C:"
            admin_env["USERNAME"] = "Administrator"
            admin_env["APPDATA"] = r"C:\Users\Administrator\AppData\Roaming"
            admin_env["LOCALAPPDATA"] = r"C:\Users\Administrator\AppData\Local"
            admin_env["PATH"] = r"C:\Users\Administrator\.gemini\bin;" + admin_env.get("PATH", "")

            # Chạy Antigravity CLI với cờ cấp quyền tự động ghi code và môi trường Administrator
            proc = await asyncio.create_subprocess_exec(
                AGY_PATH, "-p", prompt, "--dangerously-skip-permissions",
                cwd=config.BASE_DIR,
                env=admin_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            try:
                stdout_data, stderr_data = await asyncio.wait_for(proc.communicate(), timeout=300)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
                await status_msg.edit_text("⏱ <b>[Antigravity] Quá thời gian xử lý (Timeout 5 phút)!</b> Tác vụ đã bị dừng an toàn.")
                return

            elapsed = time.time() - start_time
            out_str = stdout_data.decode("utf-8", errors="ignore").strip()
            err_str = stderr_data.decode("utf-8", errors="ignore").strip()

            if proc.returncode != 0:
                err_detail = err_str or out_str or "Unknown error"
                await status_msg.edit_text(
                    f"❌ <b>[Antigravity] Xảy ra sự cố khi thực thi (Mã lỗi {proc.returncode}):</b>\n"
                    f"<code>{html.escape(err_detail[:1500])}</code>"
                )
                return

            # Kiểm tra an toàn cú pháp (Syntax Check) toàn bộ dự án trước khi áp dụng
            py_bin = os.path.join(config.BASE_DIR, "venv", "Scripts", "python.exe")
            compile_proc = await asyncio.create_subprocess_exec(
                py_bin, "-m", "py_compile", "main.py", "sniffer.py", "downloader.py", "db.py", "config.py",
                cwd=config.BASE_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            c_out, c_err = await compile_proc.communicate()

            if compile_proc.returncode != 0:
                syntax_err = c_err.decode("utf-8", errors="ignore").strip()
                await status_msg.edit_text(
                    f"⚠️ <b>[Antigravity] Đã sửa code nhưng phát hiện LỖI CÚ PHÁP:</b>\n"
                    f"<code>{html.escape(syntax_err[:1200])}</code>\n\n"
                    f"🛑 Bot <b>KHÔNG</b> khởi động lại để tránh hỏng dịch vụ. Hãy gửi tiếp lệnh: <code>/anti Sửa lỗi cú pháp trên</code> để Antigravity khắc phục."
                )
                return

            # Thành công: Báo cáo kết quả và tự động restart service
            clean_summary = out_str or err_str or "Đã hoàn thành yêu cầu từ Antigravity."
            if len(clean_summary) > 2500:
                clean_summary = clean_summary[:1200] + "\n...\n" + clean_summary[-1200:]

            await status_msg.edit_text(
                f"🎉 <b>[Antigravity] Hoàn tất và cập nhật code thành công!</b>\n"
                f"⏱ Thời gian thực thi: <code>{format_duration(elapsed)}</code>\n\n"
                f"📋 <b>Tóm tắt thay đổi từ Antigravity:</b>\n"
                f"<code>{html.escape(clean_summary)}</code>\n\n"
                f"🔄 <b>Dịch vụ MovieBot đang tự động khởi động lại để áp dụng phiên bản mới...</b>"
            )

            # Khởi động lại Windows Service an toàn và tách biệt khỏi process hiện tại
            restart_script = (
                "$svc = 'MovieBot'; "
                "Start-Sleep -Seconds 3; "
                "Restart-Service -Name $svc -Force"
            )
            creation_flags = 0
            if hasattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB"):
                creation_flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
            if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
                creation_flags |= subprocess.CREATE_NEW_PROCESS_GROUP

            try:
                subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", restart_script],
                    cwd=config.BASE_DIR,
                    creationflags=creation_flags
                )
            except Exception:
                subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", restart_script],
                    cwd=config.BASE_DIR
                )

        except Exception as e:
            await status_msg.edit_text(f"❌ <b>Lỗi hệ thống khi gọi Antigravity:</b>\n<code>{html.escape(str(e))}</code>")


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^/(?:cancel|stop)_(\d+)$"))
async def cmd_cancel_by_id(client: Client, message: Message):
    match = re.match(r"^/(?:cancel|stop)_(\d+)$", message.text.strip())
    if not match:
        return
    job_id = int(match.group(1))
    await cancel_specific_job(message, job_id)


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["stop", "cancel", "cancel_all", "stop_all"]) | filters.regex(r"^🛑 (?:Hủy tất cả|Dừng tác vụ)$")))
async def cmd_stop_or_cancel(client: Client, message: Message):
    if hasattr(message, "command") and message.command and len(message.command) >= 2:
        arg = message.command[1].strip()
        if arg.isdigit():
            await cancel_specific_job(message, int(arg))
            return
    await stop_or_cancel_all(message)


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["queue", "q"]) | filters.regex(r"^📋 Hàng đợi(?:\s*\(\d+\))?$")))
async def cmd_queue(client: Client, message: Message):
    await send_queue_status(message)


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command("status") | filters.regex(r"^📊 Trạng thái$")))
async def cmd_status(client: Client, message: Message):
    chat_id = message.chat.id
    stats = db.get_download_stats(chat_id)
    today_count = stats["today_count"]
    today_size_str = format_bytes(stats["today_bytes"])
    total_count = stats["total_count"]
    total_size_str = format_bytes(stats["total_bytes"])

    total, used, free = shutil.disk_usage(config.BASE_DIR)
    free_gb = free / (1024 ** 3)
    total_gb = total / (1024 ** 3)

    if psutil:
        cpu = psutil.cpu_percent(interval=0.2)
        mem = psutil.virtual_memory()
        mem_used_mb = mem.used / (1024 ** 2)
        mem_total_mb = mem.total / (1024 ** 2)
        ram_str = f"<code>{mem_used_mb:.0f} MB</code> / <code>{mem_total_mb:.0f} MB</code> ({mem.percent}%)"
        cpu_str = f"<code>{cpu}%</code>"
    else:
        ram_str = "N/A"
        cpu_str = "N/A"

    active_list = [j for j in ACTIVE_JOBS.values() if not j.is_cancelled() and j.state != "COMPLETED"]
    active_count = len(active_list)
    queued_count = sum(1 for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled())
    active_desc = f" ({', '.join([f'Job #{j.job_id}' for j in active_list])})" if active_count else ""

    disk_safety_badge = "🟢 An toàn" if free_gb >= MIN_FREE_DISK_GB else "🟡 Cảnh báo đĩa thấp"

    status_text = (
        "📊 <b>THỐNG KÊ TẢI & TÀI NGUYÊN VPS</b>\n"
        "──────────────────────\n"
        f"📅 <b>Hôm nay:</b> <code>{today_count} video</code> ({today_size_str})\n"
        f"🏆 <b>Tổng cộng đã tải:</b> <code>{total_count} video</code> ({total_size_str})\n"
        "──────────────────────\n"
        f"💻 <b>CPU Usage:</b> {cpu_str}\n"
        f"🧠 <b>RAM:</b> {ram_str}\n"
        f"💾 <b>Ổ cứng trống:</b> <code>{free_gb:.1f} GB</code> / <code>{total_gb:.1f} GB</code> [{disk_safety_badge}]\n"
        f"⚡ <b>Đang tải song song:</b> <code>{active_count}/{MAX_CONCURRENT_DOWNLOADS} slot</code>{active_desc}\n"
        f"⏳ <b>Trong hàng đợi:</b> <code>{queued_count} video</code>\n"
        "──────────────────────\n"
        "🟢 <b>Dual-Engine tải song song ổn định 24/24</b>"
    )
    await message.reply_text(status_text, reply_markup=build_reply_keyboard())


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command("clean") | filters.regex(r"^🧹 Dọn rác$")))
async def cmd_clean(client: Client, message: Message):
    cleaned_count = 0
    cleaned_bytes = 0

    active_prefixes = [j.file_prefix for j in ALL_JOBS.values() if j.file_prefix]
    target_dirs = [config.DOWNLOAD_DIR, config.FFMPEG_TEMP_DIR]
    for d in target_dirs:
        if not os.path.exists(d):
            continue
        for f in os.listdir(d):
            if any(f.startswith(pfx) for pfx in active_prefixes):
                continue
            fp = os.path.join(d, f)
            try:
                if os.path.isfile(fp):
                    sz = os.path.getsize(fp)
                    os.remove(fp)
                    cleaned_count += 1
                    cleaned_bytes += sz
            except Exception:
                pass

    freed_mb = cleaned_bytes / (1024 * 1024)
    await message.reply_text(
        f"🧹 <b>Đã dọn dẹp sạch sẽ bộ nhớ đệm!</b>\n"
        f"🗑 Đã xóa: <code>{cleaned_count}</code> file rác\n"
        f"💾 Giải phóng: <code>{freed_mb:.2f} MB</code>"
    )


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command("source") | filters.regex(r"^⚙️ Nguồn Referer$")))
async def cmd_source(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else message.chat.id
    args = message.command if hasattr(message, "command") and message.command else []

    if len(args) >= 2:
        subcmd = args[1].lower()
        if subcmd == "add" and len(args) >= 4:
            alias = args[2]
            ref_url = args[3]
            db.add_source(user_id, alias, ref_url)
            await message.reply_text(f"✅ Đã thêm nguồn <b>{html.escape(alias)}</b>: <code>{html.escape(ref_url)}</code>")
            return
        elif subcmd == "del" and len(args) >= 3:
            alias = args[2]
            ok = db.delete_source(user_id, alias)
            if ok:
                await message.reply_text(f"🗑 Đã xóa nguồn <b>{html.escape(alias)}</b>!")
            else:
                await message.reply_text(f"❌ Không tìm thấy nguồn <b>{html.escape(alias)}</b>.")
            return
        elif subcmd == "use" and len(args) >= 3:
            alias = args[2]
            ok = db.set_active_source(user_id, alias)
            if ok:
                await message.reply_text(f"🌟 Đã kích hoạt nguồn mặc định: <b>{html.escape(alias)}</b>!")
            else:
                await message.reply_text(f"❌ Không tìm thấy nguồn <b>{html.escape(alias)}</b>.")
            return

    sources = db.list_sources(user_id)
    if not sources:
        text = (
            "⚙️ <b>QUẢN LÝ NGUỒN REFERER (Chống chặn 403)</b>\n\n"
            "Chưa có nguồn nào được lưu.\n\n"
            "💡 <b>Cú pháp thêm:</b> <code>/source add &lt;tên&gt; &lt;url_referer&gt;</code>"
        )
    else:
        lines = ["⚙️ <b>DANH SÁCH NGUỒN REFERER ĐÃ LƯU:</b>\n"]
        for s in sources:
            active_badge = " [🟢 Đang dùng]" if s["is_active"] else ""
            lines.append(f"• <b>{html.escape(s['alias'])}</b>{active_badge}\n  ↳ <code>{html.escape(s['referer_url'])}</code>")
        first_alias = html.escape(sources[0]['alias'])
        lines.append(f"\n💡 Kích hoạt: <code>/source use {first_alias}</code> | Xóa: <code>/source del {first_alias}</code>")
        text = "\n".join(lines)

    await message.reply_text(text)


async def process_url(client: Client, message: Message, page_url: str):
    """Phân tích luồng và hiển thị các nút bấm Inline để chọn tải trực tiếp"""
    chat_id = message.chat.id

    status = await message.reply_text(
        "🌐 <b>Đang phân tích và bắt luồng video...</b>\n"
        "⚡ Tự động tối ưu hóa tốc độ tải trang..."
    )

    result = await sniff_video_streams(page_url)
    streams = result.get("streams", []) if isinstance(result, dict) else result
    title = result.get("title", "Video") if isinstance(result, dict) else "Video"
    duration = result.get("duration", 0) if isinstance(result, dict) else 0
    file_size = result.get("file_size", 0) if isinstance(result, dict) else 0

    if not streams:
        await status.edit_text(
            "❌ <b>Không tìm thấy luồng phát video khả dụng nào.</b>\n"
            "💡 Vui lòng kiểm tra lại link hoặc trang có yêu cầu đăng nhập/CAPTCHA."
        )
        return

    task_data = {
        "page_url": page_url,
        "title": title,
        "streams": streams,
        "duration": duration,
        "file_size": file_size,
        "created_at": time.time()
    }
    SNIFFED_TASKS[chat_id] = task_data
    SNIFFED_TASKS_BY_MSG[status.id] = task_data

    parsed = urlparse(page_url)
    domain = parsed.netloc
    safe_title = html.escape(title[:60])

    meta_parts = []
    if duration > 0:
        meta_parts.append(f"⏱ <b>Thời lượng:</b> <code>{format_time(duration)}</code>")
    if file_size > 0:
        meta_parts.append(f"📦 <b>Dung lượng:</b> <code>~{format_bytes(file_size)}</code>")

    lines = [f"🎬 <b>{safe_title}</b>"]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    lines.append(f"🌐 <b>Nguồn:</b> <code>{html.escape(domain)}</code>\n")
    lines.append(f"📦 <b>Tìm thấy {len(streams)} luồng khả dụng (Bấm nút bên dưới để tải):</b>\n")

    inline_buttons = []

    for idx, s in enumerate(streams, start=1):
        parsed_s = urlparse(s['url'])
        stream_file = html.escape(parsed_s.path.split('/')[-1] or "stream")
        qualities = s.get("qualities") or []
        quality_sizes = s.get("quality_sizes") or {}
        s_size = s.get("file_size") or 0

        lines.append(f"📹 <b>Luồng [{idx}]</b> (<code>{s['type']}</code>) — <code>{stream_file[:25]}</code>")

        if qualities:
            q_badges = []
            for q in qualities:
                q_key = q if q.endswith("p") else f"{q}p"
                sz = quality_sizes.get(q) or quality_sizes.get(q_key) or quality_sizes.get(q.rstrip("p"))
                if not sz and len(qualities) == 1 and s_size > 0:
                    sz = format_bytes(s_size)
                if sz:
                    q_badges.append(f"<b>{q_key}:</b> <code>~{sz}</code>")
                else:
                    q_badges.append(f"<b>{q_key}</b>")

            if len(q_badges) <= 2:
                lines.append(f"   ▫️ " + " | ".join(q_badges))
            else:
                chunk_size = 2 if any(len(b) > 25 for b in q_badges) else 3
                for i in range(0, len(q_badges), chunk_size):
                    chunk = q_badges[i:i + chunk_size]
                    lines.append("   ▫️ " + " | ".join(chunk))
        elif s_size > 0:
            lines.append(f"   ▫️ <b>Dung lượng:</b> <code>~{format_bytes(s_size)}</code>")

        if idx < len(streams):
            lines.append("")

        stream_btn_row = []
        if qualities and len(qualities) > 1:
            stream_btn_row.append(InlineKeyboardButton(f"🌟 L[{idx}] Gốc", callback_data=f"dl_{idx}_best"))
            for q in qualities:
                stream_btn_row.append(InlineKeyboardButton(f"{q}", callback_data=f"dl_{idx}_{q}"))
            stream_btn_row.append(InlineKeyboardButton(f"🎵 MP3", callback_data=f"dl_{idx}_mp3"))
            inline_buttons.append(stream_btn_row)
        else:
            inline_buttons.append([
                InlineKeyboardButton(f"🌟 Tải Luồng [{idx}]", callback_data=f"dl_{idx}_best"),
                InlineKeyboardButton(f"🎵 Tải MP3", callback_data=f"dl_{idx}_mp3")
            ])

    inline_buttons.append([
        InlineKeyboardButton("📋 Xem hàng đợi", callback_data="cmd_queue"),
        InlineKeyboardButton("🛑 Hủy tất cả", callback_data="cancel_all")
    ])

    lines.append("\n💡 <i>Bạn có thể click trực tiếp các nút bấm bên dưới để tải ngay!</i>")
    await status.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_buttons))


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command("save"))
async def cmd_save(client: Client, message: Message):
    urls = re.findall(r"https?://[^\s]+", message.text)
    if not urls:
        await message.reply_text("💡 Cú pháp: <code>/save &lt;URL_trang_web_chứa_video&gt;</code>")
        return
    await process_url(client, message, urls[0])


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^https?://[^\s]+"))
async def cmd_direct_url(client: Client, message: Message):
    urls = re.findall(r"https?://[^\s]+", message.text)
    if urls:
        await process_url(client, message, urls[0])


async def enqueue_download_job(client: Client, message: Message, task: dict, selected: dict, idx: int,
                               quality: str = None, is_audio_only: bool = False,
                               trim_start: str = None, trim_end: str = None):
    """Tạo DownloadJob và đưa vào hàng đợi song song thông minh"""
    global JOB_COUNTER
    chat_id = message.chat.id
    JOB_COUNTER += 1
    job_id = JOB_COUNTER

    if is_audio_only:
        q_label = " định dạng <b>Audio MP3 (192k)</b>"
    elif quality:
        q_label = f" chất lượng <b>{quality}p</b>"
    else:
        q_label = " chất lượng <b>tốt nhất (gốc)</b>"

    quality_sizes = selected.get("quality_sizes") or {}
    q_key = f"{quality}p" if quality else (selected.get("qualities") or [""])[0]
    sz = quality_sizes.get(q_key) or (format_bytes(selected.get("file_size")) if selected.get("file_size") else None)
    size_info = f" (<code>~{sz}</code>)" if sz and not is_audio_only else ""
    page_title = task.get("title", "Video")

    trim_info = f"\n✂️ Cắt phân đoạn: <code>{trim_start} -> {trim_end}</code>" if (trim_start and trim_end) else ""

    active_count = len([j for j in ACTIVE_JOBS.values() if not j.is_cancelled() and j.state != "COMPLETED"])
    queued_count = sum(1 for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled())

    cancel_markup = get_job_cancel_markup(job_id)

    if active_count < MAX_CONCURRENT_DOWNLOADS:
        status_text = (
            f"⚡ <b>[Job #{job_id}] Kích hoạt tải ngay (Slot {active_count + 1}/{MAX_CONCURRENT_DOWNLOADS})!</b>\n"
            f"🎬 <b>{html.escape(page_title[:50])}</b>\n"
            f"📹 Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}{trim_info}\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )
    else:
        status_text = (
            f"📥 <b>[Job #{job_id}] Đã thêm vào hàng đợi!</b> (Vị trí chờ: <b>#{queued_count + 1}</b>)\n"
            f"🎬 <b>{html.escape(page_title[:50])}</b>\n"
            f"📹 Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}{trim_info}\n"
            f"⏳ Sẽ tự động tải ngay khi có 1 trong 2 luồng đang tải hoàn tất.\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )

    job = DownloadJob(
        job_id=job_id,
        chat_id=chat_id,
        status_msg=None,
        stream_info=selected,
        quality=quality,
        page_title=page_title,
        page_url=task.get("page_url"),
        thumb_url=task.get("thumbnail") or selected.get("thumbnail"),
        is_audio_only=is_audio_only,
        trim_start=trim_start,
        trim_end=trim_end
    )
    ALL_JOBS[job_id] = job

    status_msg = await message.reply_text(status_text, reply_markup=cancel_markup)
    job.status_msg = status_msg

    await JOB_QUEUE.put(job)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^/(?:dl|get)_(\d+)(?:_(\w+))?"))
async def cmd_one_tap_download(client: Client, message: Message):
    chat_id = message.chat.id
    task = None
    if message.reply_to_message and message.reply_to_message.id in SNIFFED_TASKS_BY_MSG:
        task = SNIFFED_TASKS_BY_MSG[message.reply_to_message.id]
    elif chat_id in SNIFFED_TASKS:
        task = SNIFFED_TASKS[chat_id]

    if not task:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi link video trước.")
        return

    match = re.match(r"^/(?:dl|get)_(\d+)(?:_(\w+))?", message.text)
    if not match:
        return

    idx_str = match.group(1)
    quality_str = match.group(2)
    idx = int(idx_str) - 1

    streams = task.get("streams", [])
    if idx < 0 or idx >= len(streams):
        await message.reply_text(f"❌ Số thứ tự không hợp lệ (1 đến {len(streams)})!")
        return

    selected = streams[idx]
    is_audio_only = (quality_str and quality_str.lower() == "mp3")
    quality = None
    if not is_audio_only and quality_str and quality_str.lower() != "best":
        quality = quality_str.lower().replace("p", "").strip()

    parts = message.text.strip().split()
    trim_start = None
    trim_end = None
    if len(parts) >= 3 and (":" in parts[1] or parts[1].replace(".", "").isdigit()):
        trim_start = parts[1]
        trim_end = parts[2]

    await enqueue_download_job(client, message, task, selected, idx, quality=quality,
                               is_audio_only=is_audio_only, trim_start=trim_start, trim_end=trim_end)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command("get"))
async def cmd_get(client: Client, message: Message):
    chat_id = message.chat.id
    task = None
    if message.reply_to_message and message.reply_to_message.id in SNIFFED_TASKS_BY_MSG:
        task = SNIFFED_TASKS_BY_MSG[message.reply_to_message.id]
    elif chat_id in SNIFFED_TASKS:
        task = SNIFFED_TASKS[chat_id]

    if not task:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi link video trước.")
        return

    if len(message.command) < 2:
        await message.reply_text(
            "💡 <b>Cú pháp lệnh /get:</b>\n"
            "• <code>/get &lt;số&gt;</code> (Ví dụ: <code>/get 1</code>)\n"
            "• <code>/get &lt;số&gt; mp3</code> (Tách Audio MP3)\n"
            "• <code>/get &lt;số&gt; &lt;chất lượng&gt;</code> (Ví dụ: <code>/get 1 720p</code>)\n"
            "• <code>/get &lt;số&gt; &lt;chất lượng&gt; &lt;start&gt; &lt;end&gt;</code> (Cắt đoạn video, vd: <code>/get 1 720p 00:01:00 00:05:00</code>)"
        )
        return

    try:
        idx = int(message.command[1].strip()) - 1
        streams = task["streams"]
        if idx < 0 or idx >= len(streams):
            await message.reply_text(f"❌ Số không hợp lệ (1 đến {len(streams)})!")
            return
        selected = streams[idx]
    except ValueError:
        await message.reply_text("❌ Vui lòng nhập số hợp lệ.")
        return

    quality = None
    is_audio_only = False
    trim_start = None
    trim_end = None

    for arg in message.command[2:]:
        a_low = arg.lower()
        if a_low == "mp3":
            is_audio_only = True
        elif re.match(r"^\d{3,4}p?$", a_low):
            quality = a_low.replace("p", "")
        elif ":" in arg or arg.replace(".", "").isdigit():
            if not trim_start:
                trim_start = arg
            elif not trim_end:
                trim_end = arg

    await enqueue_download_job(client, message, task, selected, idx, quality=quality,
                               is_audio_only=is_audio_only, trim_start=trim_start, trim_end=trim_end)


# ==================== PIPELINE EXECUTION & QUEUE WORKER ====================

async def run_pipeline_job(job: DownloadJob):
    """
    Quy trình xử lý Job:
    1. Giai đoạn Tải (Download): Chạy song song độc lập tối đa 2 job.
    2. Giai đoạn Xử lý FFmpeg & Upload Telegram: Tuần tự thông qua UPLOAD_LOCK để bảo vệ CPU/RAM.
    """
    current_loop = asyncio.get_running_loop()
    job.thumb_path = os.path.join(config.DOWNLOAD_DIR, f"thumb_job_{job.job_id}_{int(time.time())}.jpg")
    cancel_markup = get_job_cancel_markup(job.job_id)

    def is_cancelled():
        return job.is_cancelled()

    def sync_progress_callback(text_to_show):
        async def edit_coro():
            try:
                await job.status_msg.edit_text(text_to_show, reply_markup=cancel_markup)
            except Exception:
                pass
        asyncio.run_coroutine_threadsafe(edit_coro(), current_loop)

    try:
        user_id = job.chat_id
        referer = job.stream_info.get("referer", "")
        if not referer or referer == job.stream_info.get("url"):
            referer = db.get_best_referer(user_id, job.stream_info["url"])

        cancel_cmd_str = f"/cancel_{job.job_id}"

        # ---------------- GIAI ĐOẠN 1: TẢI VỀ (DOWNLOAD) SONG SONG ----------------
        if not job.download_started_at:
            job.download_started_at = time.time()

        file_paths, downloaded_title = await current_loop.run_in_executor(
            None,
            download_stream,
            job.stream_info["url"],
            referer,
            job.stream_info.get("origin", ""),
            job.stream_info.get("cookie", ""),
            job.file_prefix,
            config.DOWNLOAD_DIR,
            sync_progress_callback,
            is_cancelled,
            job.quality,
            cancel_cmd_str,
            job.is_audio_only,
            job.trim_start,
            job.trim_end
        )

        job.download_ended_at = time.time()
        job.file_paths = file_paths

        if is_cancelled():
            raise DownloadCancelledException()

        final_title = job.page_title or downloaded_title or "Video"
        total_parts = len(file_paths)

        # Trích xuất poster gốc chất lượng cao nếu có
        created_thumb = None
        if job.thumb_url:
            created_thumb = await current_loop.run_in_executor(
                None, download_remote_poster, job.thumb_url, job.thumb_path
            )

        # Lấy địa chỉ lưu trữ cấu hình (Saved Messages hoặc Kênh riêng)
        raw_dest = db.get_upload_destination() or "me"
        try:
            target_dest = int(raw_dest)
        except ValueError:
            target_dest = raw_dest
        dest_title = "Saved Messages" if str(target_dest) == "me" else f"Kênh/Chat ({target_dest})"

        job.state = "WAITING_UPLOAD"
        try:
            await job.status_msg.edit_text(
                f"⏳ <b>[Job #{job.job_id}] Tải về máy chủ hoàn tất!</b>\n"
                f"🎬 <b>{html.escape(final_title[:50])}</b>\n"
                f"⏳ Đang xếp hàng đợi lượt upload lên {dest_title}...",
                reply_markup=cancel_markup
            )
        except Exception:
            pass

        # ---------------- GIAI ĐOẠN 2: XỬ LÝ FFMPEG & UPLOAD TUẦN TỰ ----------------
        async with UPLOAD_LOCK:
            if is_cancelled():
                raise DownloadCancelledException()

            job.state = "UPLOADING"
            job.upload_started_at = time.time()

            source_url = job.page_url or job.stream_info.get("referer") or job.stream_info.get("url")
            clean_title, hashtags = clean_and_tag_title(final_title, source_url, job.quality)

            for idx, file_path in enumerate(file_paths, start=1):
                if is_cancelled():
                    raise DownloadCancelledException()

                part_suffix = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""
                tracker = UploadTracker(job.status_msg, job_id=job.job_id, cancel_check=is_cancelled)

                if job.is_audio_only:
                    duration = int(get_media_duration(file_path))
                    caption = f"{hashtags}\n🔗 <code>{html.escape(source_url)}</code>{part_suffix}"
                    parsed_u = urlparse(source_url)
                    performer = parsed_u.netloc or "Audio"
                    await user.send_audio(
                        chat_id=target_dest,
                        audio=file_path,
                        caption=caption,
                        title=clean_title[:60],
                        performer=performer,
                        duration=duration,
                        thumb=created_thumb,
                        progress=tracker.callback
                    )
                else:
                    duration, width, height = get_video_metadata(file_path)
                    if not created_thumb:
                        created_thumb = generate_thumbnail(file_path, job.thumb_path, duration)
                    caption = f"🎬 <b>{html.escape(clean_title)}</b>\n{hashtags}\n🔗 <code>{html.escape(source_url)}</code>{part_suffix}"

                    await user.send_video(
                        chat_id=target_dest,
                        video=file_path,
                        caption=caption,
                        duration=duration,
                        width=width,
                        height=height,
                        thumb=created_thumb,
                        supports_streaming=True,
                        progress=tracker.callback
                    )

            job.state = "COMPLETED"
            job.completed_at = time.time()
            total_bytes_downloaded = sum(os.path.getsize(fp) for fp in file_paths if os.path.exists(fp))
            try:
                db.record_download(job.chat_id, clean_title, total_bytes_downloaded)
            except Exception:
                pass

            size_text = format_bytes(total_bytes_downloaded)

            total_time = max(0.0, job.completed_at - job.created_at)
            dl_time = max(0.0, (job.download_ended_at - job.download_started_at)) if (job.download_started_at and job.download_ended_at) else 0.0
            up_time = max(0.0, (job.completed_at - job.upload_started_at)) if job.upload_started_at else 0.0
            queue_wait = max(0.0, (job.download_started_at - job.created_at)) if (job.download_started_at and job.download_started_at > job.created_at) else 0.0

            time_parts = []
            if queue_wait >= 5:
                time_parts.append(f"Chờ: <code>{format_duration(queue_wait)}</code>")
            if dl_time > 0:
                time_parts.append(f"Tải: <code>{format_duration(dl_time)}</code>")
            if up_time > 0:
                time_parts.append(f"Upload: <code>{format_duration(up_time)}</code>")

            time_detail = f" ({' | '.join(time_parts)})" if time_parts else ""
            total_time_text = f"⏱ <b>Tổng thời gian:</b> <code>{format_duration(total_time)}</code>{time_detail}"

            await job.status_msg.edit_text(
                f"🎉 <b>[Job #{job.job_id}] Đã lưu thành công vào {dest_title}!</b>\n"
                f"🎬 <b>{html.escape(clean_title)}</b>\n"
                f"🏷 {hashtags}\n"
                f"📦 Dung lượng: <code>{size_text}</code> | <code>{len(file_paths)} file</code>\n"
                f"{total_time_text}\n"
                f"🔗 Nguồn: <code>{html.escape(source_url)}</code>\n\n"
                f"💡 Bot đang tự động xử lý tác vụ kế tiếp trong hàng đợi.",
                reply_markup=None
            )

    except (asyncio.CancelledError, DownloadCancelledException):
        job.state = "CANCELLED"
        elapsed = time.time() - job.created_at
        try:
            await job.status_msg.edit_text(
                f"🛑 <b>[Job #{job.job_id}] Đã bị hủy bỏ thành công.</b>\n"
                f"🎬 <b>{html.escape(job.page_title[:50])}</b>\n"
                f"⏱ Đã chạy: <code>{format_duration(elapsed)}</code>",
                reply_markup=None
            )
        except Exception:
            pass

    except Exception as e:
        job.state = "ERROR"
        import traceback
        full_tb = traceback.format_exc()
        print(f"Pipeline error for job #{job.job_id}:\n{full_tb}", flush=True)

        lines = [line.strip() for line in full_tb.splitlines() if line.strip()]
        clean_lines = [l for l in lines if not l.startswith("^")]
        error_detail = clean_lines[-1] if clean_lines else repr(e)
        clean_err = html.escape(re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', error_detail))

        try:
            await job.status_msg.edit_text(
                f"❌ <b>[Job #{job.job_id}] Gặp sự cố:</b>\n<code>{clean_err[:350]}</code>\n"
                f"👉 Bạn có thể thử lại hoặc chọn luồng khác.",
                reply_markup=None
            )
        except Exception:
            pass

    finally:
        for f in job.file_paths:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

        if os.path.exists(job.thumb_path):
            try:
                os.remove(job.thumb_path)
            except Exception:
                pass

        pattern = os.path.join(config.DOWNLOAD_DIR, f"{job.file_prefix}*")
        for temp_f in glob.glob(pattern):
            try:
                os.remove(temp_f)
            except Exception:
                pass

        ACTIVE_JOBS.pop(job.job_id, None)
        ALL_JOBS.pop(job.job_id, None)


async def queue_worker_loop():
    """Dispatcher điều phối tải song song tối đa 2 job cùng lúc kèm phanh an toàn đĩa"""
    while True:
        try:
            active_running = [
                j for j in ACTIVE_JOBS.values()
                if j.state in ("DOWNLOADING", "WAITING_UPLOAD", "UPLOADING") and not j.is_cancelled()
            ]

            if len(active_running) < MAX_CONCURRENT_DOWNLOADS and not JOB_QUEUE.empty():
                total, used, free = shutil.disk_usage(config.BASE_DIR)
                free_gb = free / (1024 ** 3)

                # Phanh an toàn đĩa: Nếu đang có 1 job chạy và đĩa trống dưới 4 GB, đợi job 1 upload và dọn đĩa
                if len(active_running) >= 1 and free_gb < MIN_FREE_DISK_GB:
                    await asyncio.sleep(2)
                    continue

                job = await JOB_QUEUE.get()
                if job.is_cancelled():
                    job.state = "CANCELLED"
                    ALL_JOBS.pop(job.job_id, None)
                    JOB_QUEUE.task_done()
                    continue

                ACTIVE_JOBS[job.job_id] = job
                job.state = "DOWNLOADING"
                job.download_started_at = time.time()
                cancel_markup = get_job_cancel_markup(job.job_id)
                try:
                    slot_num = len(active_running) + 1
                    await job.status_msg.edit_text(
                        f"🚀 <b>[Job #{job.job_id}] Bắt đầu tải song song (Slot {slot_num}/{MAX_CONCURRENT_DOWNLOADS})!</b>\n"
                        f"🎬 <b>{html.escape(job.page_title[:50])}</b>\n"
                        f"⏳ Đang kết nối server và lấy dữ liệu...\n"
                        f"👉 Bấm nút bên dưới để hủy ngay tác vụ này.",
                        reply_markup=cancel_markup
                    )
                except Exception:
                    pass

                job_task = asyncio.create_task(run_pipeline_job(job))
                job.async_task = job_task
                JOB_QUEUE.task_done()
            else:
                await asyncio.sleep(1)
        except Exception as e:
            print(f"Queue dispatcher error: {e}", flush=True)
            await asyncio.sleep(1)


async def main():
    print("Dual-Engine Movie Vault is starting with Parallel Download Dispatcher...")
    for d in [config.DOWNLOAD_DIR, config.FFMPEG_TEMP_DIR]:
        if os.path.exists(d):
            for item in os.listdir(d):
                p = os.path.join(d, item)
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except Exception:
                    pass

    await bot.start()
    await user.start()
    asyncio.create_task(queue_worker_loop())
    print("Dual-Engine Movie Vault is fully running (Max 2 Parallel Downloads + Sequential Upload)!")
    await idle()
    await bot.stop()
    await user.stop()


if __name__ == "__main__":
    bot.run(main())