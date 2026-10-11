import sys
import os
import re
import glob
import time
import html
import shutil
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
    format_bytes,
    DownloadCancelledException,
    get_video_metadata,
    generate_thumbnail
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
                 quality: str = None, page_title: str = None, page_url: str = None):
        self.job_id = job_id
        self.chat_id = chat_id
        self.status_msg = status_msg
        self.stream_info = stream_info
        self.quality = quality
        self.page_title = page_title or "Video"
        self.page_url = page_url
        self.created_at = time.time()
        self.cancel_flag = False
        self.state = "QUEUED"  # QUEUED, DOWNLOADING, UPLOADING, COMPLETED, CANCELLED, ERROR
        self.file_paths = []
        self.thumb_path = ""
        self.file_prefix = f"vid_job_{job_id}_{int(time.time())}"
        self.async_task: asyncio.Task = None

    def is_cancelled(self) -> bool:
        return self.cancel_flag

    def cancel(self):
        self.cancel_flag = True
        self.state = "CANCELLED"
        if self.async_task and not self.async_task.done():
            self.async_task.cancel()


JOB_COUNTER = 0
JOB_QUEUE = asyncio.Queue()
ACTIVE_JOB: DownloadJob = None
ALL_JOBS: dict[int, DownloadJob] = {}  # job_id -> DownloadJob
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

    if stopped_count > 0:
        await message.reply_text(f"🛑 <b>Đã hủy toàn bộ {stopped_count} tác vụ đang tải và trong hàng đợi!</b>")
    else:
        await message.reply_text("ℹ️ Không có tác vụ hay hàng đợi nào đang hoạt động.")


async def send_queue_status(message: Message):
    """Hiển thị danh sách hàng đợi với các nút bấm Inline hủy tương ứng"""
    lines = ["📋 <b>DANH SÁCH HÀNG ĐỢI TẢI PHIM</b>\n──────────────────────"]
    btn_rows = []

    active = ACTIVE_JOB if (ACTIVE_JOB and not ACTIVE_JOB.is_cancelled()) else None
    if active:
        q_str = f" ({active.quality}p)" if active.quality else " (Gốc)"
        lines.append(f"▶️ <b>Đang tải: [Job #{active.job_id}]</b>{q_str}")
        lines.append(f"  🎬 <b>{html.escape(active.page_title[:45])}</b>")
        lines.append(f"  ⚡ Trạng thái: <code>{active.state}</code>")
        btn_rows.append([InlineKeyboardButton(f"🛑 Hủy Job #{active.job_id} (Đang tải)", callback_data=f"cancel_{active.job_id}")])

    queued_jobs = [j for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled()]
    if queued_jobs:
        lines.append(f"\n⏳ <b>Đang chờ xử lý ({len(queued_jobs)} tác vụ):</b>")
        for q_idx, qj in enumerate(queued_jobs, start=1):
            q_str = f" ({qj.quality}p)" if qj.quality else " (Gốc)"
            lines.append(f"<b>{q_idx}. [Job #{qj.job_id}]</b> <code>{html.escape(qj.page_title[:35])}</code>{q_str}")
            btn_rows.append([InlineKeyboardButton(f"🛑 Hủy Job #{qj.job_id} (Chờ)", callback_data=f"cancel_{qj.job_id}")])
    elif not active:
        lines.append("ℹ️ Hiện tại không có tác vụ nào đang tải hoặc chờ.")
        lines.append("💡 Hãy gửi link video/phim để bắt đầu tải!")

    if active or queued_jobs:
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
    quality = quality_str.lower().replace("p", "").strip() if quality_str else None
    if quality == "best":
        quality = None

    await enqueue_download_job(bot, query.message, task, selected, idx, quality)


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
        "💡 <b>Tính năng nổi bật:</b>\n"
        "1️⃣ <b>Gửi link trực tiếp:</b> Dán link video/phim bất kỳ vào nhóm.\n"
        "2️⃣ <b>Nút bấm Inline trực tiếp:</b> Click chọn chất lượng và <b>nút [ 🛑 Hủy Job ]</b> trực tiếp dưới từng tin nhắn!\n"
        "3️⃣ <b>Cơ chế Hàng đợi (Queue):</b> Cho phép chọn tải nhiều phim liên tiếp. Bot sẽ tự động tải tuần tự an toàn.\n"
        "4️⃣ <b>Tự động tối ưu:</b> Tạo Thumbnail, metadata, chuẩn Faststart MP4 và lưu vào <b>Saved Messages</b> cá nhân!\n"
        "──────────────────────\n"
        "🛠 <b>Lệnh nhanh:</b>\n"
        "📋 <code>/queue</code> — Xem danh sách hàng đợi\n"
        "🛑 <code>/cancel_1</code> — Hủy Job #1 (hoặc bấm nút dưới tin nhắn)\n"
        "🛑 <code>/cancel_all</code> — Hủy toàn bộ hàng đợi\n"
        "📊 <code>/status</code> — Xem thống kê VPS\n"
        "🧹 <code>/clean</code> — Dọn file tạm\n"
        "⚙️ <code>/source</code> — Quản lý Referer chống chặn\n"
    )
    await message.reply_text(help_text, reply_markup=build_reply_keyboard())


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

    active_count = 1 if (ACTIVE_JOB and not ACTIVE_JOB.is_cancelled()) else 0
    queued_count = sum(1 for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled())
    active_title = f" ([Job #{ACTIVE_JOB.job_id}] {ACTIVE_JOB.page_title[:25]}...)" if active_count else ""

    status_text = (
        "📊 <b>THỐNG KÊ TẢI & TÀI NGUYÊN VPS</b>\n"
        "──────────────────────\n"
        f"📅 <b>Hôm nay:</b> <code>{today_count} video</code> ({today_size_str})\n"
        f"🏆 <b>Tổng cộng đã tải:</b> <code>{total_count} video</code> ({total_size_str})\n"
        "──────────────────────\n"
        f"💻 <b>CPU Usage:</b> {cpu_str}\n"
        f"🧠 <b>RAM:</b> {ram_str}\n"
        f"💾 <b>Ổ cứng trống:</b> <code>{free_gb:.1f} GB</code> / <code>{total_gb:.1f} GB</code>\n"
        f"⚡ <b>Đang tải:</b> <code>{active_count}</code>{active_title}\n"
        f"⏳ <b>Trong hàng đợi:</b> <code>{queued_count} video</code>\n"
        "──────────────────────\n"
        "🟢 <b>Dual-Engine hoạt động ổn định 24/24</b>"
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

        size_badge = f" (<code>~{format_bytes(s_size)}</code>)" if s_size > 0 and not qualities else ""
        lines.append(f"📹 <b>Luồng [{idx}]</b> (<code>{s['type']}</code>){size_badge} — <code>{stream_file[:25]}</code>")

        stream_btn_row = []
        if qualities and len(qualities) > 1:
            stream_btn_row.append(InlineKeyboardButton(f"🌟 L[{idx}] Gốc", callback_data=f"dl_{idx}_best"))
            for q in qualities:
                stream_btn_row.append(InlineKeyboardButton(f"{q}", callback_data=f"dl_{idx}_{q}"))
            inline_buttons.append(stream_btn_row)
        else:
            inline_buttons.append([InlineKeyboardButton(f"🌟 Tải Luồng [{idx}]", callback_data=f"dl_{idx}_best")])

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


async def enqueue_download_job(client: Client, message: Message, task: dict, selected: dict, idx: int, quality: str = None):
    """Tạo DownloadJob và đưa vào hàng đợi tuần tự"""
    global JOB_COUNTER
    chat_id = message.chat.id
    JOB_COUNTER += 1
    job_id = JOB_COUNTER

    q_label = f" chất lượng <b>{quality}p</b>" if quality else " chất lượng <b>tốt nhất (gốc)</b>"
    quality_sizes = selected.get("quality_sizes") or {}
    q_key = f"{quality}p" if quality else (selected.get("qualities") or [""])[0]
    sz = quality_sizes.get(q_key) or (format_bytes(selected.get("file_size")) if selected.get("file_size") else None)
    size_info = f" (<code>~{sz}</code>)" if sz else ""
    page_title = task.get("title", "Video")

    is_busy = (ACTIVE_JOB is not None and not ACTIVE_JOB.is_cancelled())
    queued_count = sum(1 for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled())

    cancel_markup = get_job_cancel_markup(job_id)

    if is_busy:
        status_text = (
            f"📥 <b>[Job #{job_id}] Đã thêm vào hàng đợi!</b> (Vị trí: <b>#{queued_count + 1}</b>)\n"
            f"🎬 <b>{html.escape(page_title[:50])}</b>\n"
            f"📹 Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}\n"
            f"⏳ Sẽ tự động tải khi tác vụ trước hoàn tất.\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )
    else:
        status_text = (
            f"⏳ <b>[Job #{job_id}] Đang chuẩn bị kết nối...</b>\n"
            f"🎬 <b>{html.escape(page_title[:50])}</b>\n"
            f"📹 Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )

    job = DownloadJob(
        job_id=job_id,
        chat_id=chat_id,
        status_msg=None,
        stream_info=selected,
        quality=quality,
        page_title=page_title,
        page_url=task.get("page_url")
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
    quality = quality_str.lower().replace("p", "").strip() if quality_str else None
    if quality == "best":
        quality = None

    await enqueue_download_job(client, message, task, selected, idx, quality)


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
        await message.reply_text("💡 Cú pháp: <code>/get &lt;số&gt;</code> (Ví dụ: <code>/get 1</code>)")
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
    if len(message.command) >= 3:
        quality = message.command[2].lower().replace("p", "").strip()
        if quality == "best":
            quality = None

    await enqueue_download_job(client, message, task, selected, idx, quality)


# ==================== PIPELINE EXECUTION & QUEUE WORKER ====================

async def run_pipeline_job(job: DownloadJob):
    """Chạy quy trình Tải (Userbot worker) -> Xử lý Faststart -> Upload vào Saved Messages cá nhân"""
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
            cancel_cmd_str
        )

        job.file_paths = file_paths

        if is_cancelled():
            raise DownloadCancelledException()

        final_title = job.page_title or downloaded_title or "Video"
        total_parts = len(file_paths)

        job.state = "UPLOADING"

        for idx, file_path in enumerate(file_paths, start=1):
            if is_cancelled():
                raise DownloadCancelledException()

            part_suffix = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""

            duration, width, height = get_video_metadata(file_path)
            created_thumb = generate_thumbnail(file_path, job.thumb_path, duration)

            tracker = UploadTracker(job.status_msg, job_id=job.job_id, cancel_check=is_cancelled)
            source_url = job.page_url or job.stream_info.get("referer") or job.stream_info.get("url")
            caption = f"{source_url}{part_suffix}"

            # Userbot đẩy trực tiếp vào Saved Messages 'me' không giới hạn
            await user.send_video(
                chat_id="me",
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
        total_bytes_downloaded = sum(os.path.getsize(fp) for fp in file_paths if os.path.exists(fp))
        try:
            db.record_download(job.chat_id, final_title, total_bytes_downloaded)
        except Exception:
            pass

        size_text = format_bytes(total_bytes_downloaded)
        await job.status_msg.edit_text(
            f"🎉 <b>[Job #{job.job_id}] Đã lưu thành công vào Saved Messages!</b>\n"
            f"🎬 <b>{html.escape(final_title)}</b>\n"
            f"📦 Dung lượng: <code>{size_text}</code> | <code>{len(file_paths)} file</code>\n"
            f"🔗 Nguồn: <code>{html.escape(source_url)}</code>\n\n"
            f"💡 Bot đang tự động chuyển sang tác vụ kế tiếp (nếu có).",
            reply_markup=None
        )

    except (asyncio.CancelledError, DownloadCancelledException):
        job.state = "CANCELLED"
        try:
            await job.status_msg.edit_text(
                f"🛑 <b>[Job #{job.job_id}] Đã bị hủy bỏ thành công.</b>\n"
                f"🎬 <b>{html.escape(job.page_title[:50])}</b>",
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


async def queue_worker_loop():
    """Worker chạy nền xử lý các tác vụ tải tuần tự từng cái một"""
    global ACTIVE_JOB
    while True:
        job = await JOB_QUEUE.get()
        try:
            if job.is_cancelled():
                job.state = "CANCELLED"
                try:
                    await job.status_msg.edit_text(
                        f"🛑 <b>[Job #{job.job_id}] Đã bị hủy trước khi bắt đầu tải.</b>\n"
                        f"🎬 <b>{html.escape(job.page_title[:50])}</b>",
                        reply_markup=None
                    )
                except Exception:
                    pass
                continue

            ACTIVE_JOB = job
            job.state = "DOWNLOADING"
            cancel_markup = get_job_cancel_markup(job.job_id)
            try:
                await job.status_msg.edit_text(
                    f"🚀 <b>[Job #{job.job_id}] Bắt đầu xử lý!</b>\n"
                    f"🎬 <b>{html.escape(job.page_title[:50])}</b>\n"
                    f"⏳ Đang kết nối server và lấy dữ liệu...\n"
                    f"👉 Bấm nút bên dưới để hủy ngay tác vụ này.",
                    reply_markup=cancel_markup
                )
            except Exception:
                pass

            job_task = asyncio.create_task(run_pipeline_job(job))
            job.async_task = job_task
            try:
                await job_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"Exception in job #{job.job_id}: {e}", flush=True)

        finally:
            ACTIVE_JOB = None
            ALL_JOBS.pop(job.job_id, None)
            JOB_QUEUE.task_done()


async def main():
    print("Dual-Engine Movie Vault is starting...")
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
    print("Dual-Engine Movie Vault is fully running with real Inline Cancel Buttons!")
    await idle()
    await bot.stop()
    await user.stop()


if __name__ == "__main__":
    bot.run(main())