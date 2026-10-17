import sys
import os
import re
import glob
import time
import html
import shutil
import subprocess
import asyncio
import logging
from datetime import datetime
from urllib.parse import urlparse

from collections import deque
import threading

logger = logging.getLogger("MovieBot")

if sys.platform.startswith("win"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

# Hệ thống tự quản lý Log: Luôn duy trì 500 dòng log gần nhất trong file bot_runtime.log
LOG_BUFFER = deque(maxlen=500)
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_runtime.log")
LOG_LOCK = threading.Lock()
LAST_FLUSH_TIME = 0.0

def _flush_buffer_to_disk_locked():
    """Ghi đè nội dung 500 dòng log gần nhất vào file bot_runtime.log"""
    try:
        content = "\n".join(list(LOG_BUFFER))
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write(content + "\n")
    except Exception:
        pass

class RingBufferLogger:
    def __init__(self, original_stream):
        self.original_stream = original_stream

    def write(self, data):
        global LAST_FLUSH_TIME
        if not data:
            return
        try:
            self.original_stream.write(data)
            self.original_stream.flush()
        except Exception:
            pass

        # Ghi vào buffer và tự động cập nhật file bot_runtime.log
        if data.strip():
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with LOG_LOCK:
                for line in data.splitlines():
                    clean_line = line.strip()
                    if clean_line:
                        formatted = f"[{ts}] {clean_line}"
                        LOG_BUFFER.append(formatted)
                
                # Cập nhật file bot_runtime.log ngay lập tức (giới hạn tối đa 1 lần/giây để không nghẽn ổ đĩa)
                now = time.time()
                if now - LAST_FLUSH_TIME >= 1.0 or len(LOG_BUFFER) < 5:
                    LAST_FLUSH_TIME = now
                    _flush_buffer_to_disk_locked()

    def flush(self):
        try:
            self.original_stream.flush()
        except Exception:
            pass
        with LOG_LOCK:
            _flush_buffer_to_disk_locked()

    def isatty(self):
        return getattr(self.original_stream, "isatty", lambda: False)()

sys.stdout = RingBufferLogger(sys.stdout)
sys.stderr = RingBufferLogger(sys.stderr)


def get_recent_logs(lines: int = 100) -> str:
    """Lấy N dòng log gần nhất từ Ring Buffer"""
    with LOG_LOCK:
        selected = list(LOG_BUFFER)[-lines:]
    return "\n".join(selected)


def dump_logs_to_file():
    """Ghi 500 dòng log hiện tại vào file bot_runtime.log"""
    try:
        with LOG_LOCK:
            content = "\n".join(list(LOG_BUFFER))
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write(content + "\n")
    except Exception:
        pass

import pyrogram.utils
# Vá lỗi giới hạn peer ID của Pyrogram: mở rộng MIN_CHANNEL_ID để hỗ trợ Supergroup 64-bit (-100...)
pyrogram.utils.MIN_CHANNEL_ID = -10099999999999
pyrogram.utils.MAX_CHANNEL_ID = -1000000000000
pyrogram.utils.MIN_CHAT_ID = -999999999999

from pyrogram import Client, filters, idle, raw, errors
from pyrogram.enums import ParseMode, ChatType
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
from sniffer import sniff_video_streams, cleanup_zombie_playwright_browsers, PlaywrightPool
from downloader import (
    download_stream,
    make_progress_bar,
    format_time,
    format_duration,
    format_bytes,
    DownloadCancelledException,
    get_media_duration,
    get_video_metadata,
    generate_thumbnail,
    download_remote_poster,
    clean_and_tag_title,
    trim_video,
    convert_to_mp3,
    parse_time_to_seconds
)

if "get_media_duration" not in globals():
    try:
        from downloader import get_media_duration
    except ImportError:
        def get_media_duration(file_path: str) -> float:
            return 0.0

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

def is_authorized_admin(user_id: int) -> bool:
    """Kiểm tra quyền Admin cho các lệnh nhạy cảm (/anti, /clean, /dest...)"""
    if not config.ADMIN_USER_IDS:
        return True
    return bool(user_id and user_id in config.ADMIN_USER_IDS)


class DownloadJob:
    """Đại diện cho một tác vụ tải phim trong hàng đợi"""
    def __init__(self, job_id: int, chat_id: int, status_msg: Message, stream_info: dict,
                 quality: str = None, page_title: str = None, page_url: str = None,
                 thumb_url: str = None, is_audio_only: bool = False,
                 trim_start: str = None, trim_end: str = None,
                 part_index: int = 1, total_parts: int = 1):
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
        self.part_index = part_index
        self.total_parts = total_parts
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

class TTLCache(dict):
    """Từ điển tự động hết hạn các mục sau ttl_seconds và giới hạn max_size để chống rò rỉ RAM"""
    def __init__(self, max_size: int = 150, ttl_seconds: int = 3600):
        super().__init__()
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self._timestamps = {}

    def __setitem__(self, key, value):
        self._cleanup()
        super().__setitem__(key, value)
        self._timestamps[key] = time.time()
        if len(self) > self.max_size:
            oldest_key = min(self._timestamps, key=self._timestamps.get)
            self.pop(oldest_key, None)

    def __getitem__(self, key):
        self._cleanup_key(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._cleanup_key(key)
        return super().get(key, default)

    def __contains__(self, key):
        self._cleanup_key(key)
        return super().__contains__(key)

    def pop(self, key, default=None):
        self._timestamps.pop(key, None)
        return super().pop(key, default)

    def __len__(self):
        self._cleanup()
        return super().__len__()

    def keys(self):
        self._cleanup()
        return super().keys()

    def values(self):
        self._cleanup()
        return super().values()

    def items(self):
        self._cleanup()
        return super().items()

    def _cleanup_key(self, key):
        if key in self._timestamps:
            if time.time() - self._timestamps[key] > self.ttl_seconds:
                self._timestamps.pop(key, None)
                super().pop(key, None)

    def _cleanup(self):
        now = time.time()
        expired = [k for k, t in self._timestamps.items() if now - t > self.ttl_seconds]
        for k in expired:
            self._timestamps.pop(k, None)
            super().pop(k, None)


UPLOAD_LOCK = asyncio.Lock()
JOB_COUNTER = 0
JOB_QUEUE = asyncio.Queue()
ACTIVE_JOBS: dict[int, DownloadJob] = {}  # job_id -> DownloadJob (đang tải hoặc chờ upload)
ALL_JOBS: dict[int, DownloadJob] = {}     # job_id -> DownloadJob (bao gồm cả trong hàng đợi)
SNIFFED_TASKS = TTLCache(max_size=100, ttl_seconds=3600)        # chat_id -> latest sniffed dict (TTL 1h)
SNIFFED_TASKS_BY_MSG = TTLCache(max_size=200, ttl_seconds=3600) # msg_id -> sniffed dict (TTL 1h)
BOT_START_TIME = time.time()


def get_job_cancel_markup(job_id: int) -> InlineKeyboardMarkup:
    """Tạo nút bấm Inline hủy trực tiếp dưới tin nhắn tiến trình"""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🛑 Hủy Job #{job_id}", callback_data=f"cancel_{job_id}")]
    ])


async def auto_delete_message(msg: Message, delay_seconds: int = 30):
    """Tự động xóa tin nhắn sau một khoảng thời gian để giữ nhóm chat luôn tinh gọn, tránh trôi tiến trình"""
    if not msg:
        return
    try:
        await asyncio.sleep(delay_seconds)
        await msg.delete()
    except Exception:
        pass


def build_reply_keyboard() -> ReplyKeyboardMarkup:
    """Bàn phím Reply Keyboard bổ trợ ở đáy màn hình"""
    mode = db.get_download_mode()
    mode_btn_text = "🎬 Mode: Phim" if mode == "movie" else "🎵 Mode: MP3"
    return ReplyKeyboardMarkup([
        [KeyboardButton(mode_btn_text), KeyboardButton("📊 Trạng thái")],
        [KeyboardButton("📋 Hàng đợi"), KeyboardButton("🛑 Hủy tất cả")],
        [KeyboardButton("🎯 Nơi lưu"), KeyboardButton("🧹 Dọn rác")],
        [KeyboardButton("🍪 Cookies"), KeyboardButton("❓ Trợ giúp")]
    ], resize_keyboard=True)


class UploadTracker:
    def __init__(self, message: Message, job_id: int, cancel_check=None, dest_title: str = "Saved Messages", is_audio: bool = False):
        self.message = message
        self.job_id = job_id
        self.dest_title = dest_title
        self.is_audio = is_audio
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
        media_label = "Audio MP3" if self.is_audio else "video"
        media_icon = "🎵" if self.is_audio else "📤"

        try:
            await self.message.edit_text(
                f"{media_icon} <b>[Job #{self.job_id}] Đang tải {media_label} lên {self.dest_title}...</b>\n"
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
            ans = await message.reply_text(f"ℹ️ <b>[Job #{job_id}]</b> không tồn tại hoặc đã hoàn tất/hủy trước đó.")
            asyncio.create_task(auto_delete_message(ans, delay_seconds=15))
        return

    job.cancel()
    if job.state == "QUEUED":
        try:
            await job.status_msg.edit_text(
                f"🛑 <b>[Job #{job.job_id}] Đã xóa khỏi hàng đợi thành công!</b>\n"
                f"🎬 <b>{html.escape(job.page_title[:50])}</b>",
                reply_markup=None
            )
            asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=15))
        except Exception:
            pass

    ACTIVE_JOBS.pop(job_id, None)
    if message:
        ans = await message.reply_text(
            f"🛑 <b>Đã hủy thành công [Job #{job_id}]!</b>\n"
            f"🎬 <b>{html.escape(job.page_title[:50])}</b>"
        )
        asyncio.create_task(auto_delete_message(ans, delay_seconds=15))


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
                asyncio.create_task(auto_delete_message(j.status_msg, delay_seconds=15))
            except Exception:
                pass

    ACTIVE_JOBS.clear()
    if stopped_count > 0:
        ans = await message.reply_text(f"🛑 <b>Đã hủy toàn bộ {stopped_count} tác vụ đang tải và trong hàng đợi!</b>")
        asyncio.create_task(auto_delete_message(ans, delay_seconds=15))
    else:
        ans = await message.reply_text("ℹ️ Không có tác vụ hay hàng đợi nào đang hoạt động.")
        asyncio.create_task(auto_delete_message(ans, delay_seconds=15))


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
    current_mode = db.get_download_mode()
    is_audio_only = (current_mode == "mp3") or (quality_str and quality_str.lower() == "mp3")
    quality = None
    if not is_audio_only and quality_str and quality_str.lower() != "best":
        quality = quality_str.lower().replace("p", "").strip()

    await enqueue_download_job(bot, query.message, task, selected, idx, quality=quality, is_audio_only=is_audio_only, reuse_message=True)


@bot.on_callback_query(filters.regex(r"^cut_m_(\d+)$"))
async def cb_cut_menu(client: Client, query: CallbackQuery):
    idx_str = query.matches[0].group(1)
    idx = int(idx_str) - 1

    task = SNIFFED_TASKS_BY_MSG.get(query.message.id) or SNIFFED_TASKS.get(query.message.chat.id)
    if not task:
        await query.answer("⚠️ Phiên quét đã hết hạn. Hãy gửi lại link video.", show_alert=True)
        return

    streams = task.get("streams", [])
    if idx < 0 or idx >= len(streams):
        await query.answer("❌ Luồng không hợp lệ.", show_alert=True)
        return

    selected = streams[idx]
    qualities = selected.get("qualities") or []
    title = task.get("title", "Video")

    current_mode = db.get_download_mode()
    if current_mode == "mp3":
        # Ở chế độ MP3, không cần chọn độ phân giải video, chuyển thẳng sang chọn thời gian cắt MP3
        await show_cut_time_menu(query, task, idx, quality="mp3")
        return

    # Nếu luồng có nhiều chất lượng (720p, 480p,...), cho người dùng chọn chất lượng trước
    if qualities and len(qualities) > 1:
        lines = [
            f"✂️ <b>CHỌN CHẤT LƯỢNG CẦN CẮT — LUỒNG [{idx + 1}]</b>",
            f"🎬 <b>{html.escape(title[:55])}</b>\n",
            "👇 Chọn chất lượng bạn muốn cắt đoạn tải về:"
        ]
        q_buttons = []
        row = [InlineKeyboardButton("🌟 Gốc", callback_data=f"cut_q_{idx + 1}_best")]
        for q in qualities:
            row.append(InlineKeyboardButton(f"{q}", callback_data=f"cut_q_{idx + 1}_{q}"))
            if len(row) >= 4:
                q_buttons.append(row)
                row = []
        if row:
            q_buttons.append(row)
        q_buttons.append([InlineKeyboardButton("🔙 Quay lại", callback_data="cut_back")])
        await query.answer()
        try:
            await query.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(q_buttons))
        except Exception:
            pass
        return

    # Nếu chỉ có 1 chất lượng hoặc direct, chuyển thẳng sang chọn thời gian
    await show_cut_time_menu(query, task, idx, quality=None)


@bot.on_callback_query(filters.regex(r"^cut_q_(\d+)_(\w+)$"))
async def cb_cut_quality_select(client: Client, query: CallbackQuery):
    idx = int(query.matches[0].group(1)) - 1
    quality = query.matches[0].group(2)
    quality_val = None if quality == "best" else quality

    task = SNIFFED_TASKS_BY_MSG.get(query.message.id) or SNIFFED_TASKS.get(query.message.chat.id)
    if not task:
        await query.answer("⚠️ Phiên quét đã hết hạn. Hãy gửi lại link video.", show_alert=True)
        return

    await show_cut_time_menu(query, task, idx, quality=quality_val)


async def show_cut_time_menu(query: CallbackQuery, task: dict, idx: int, quality: str = None):
    """Hiển thị menu chọn thời gian cắt với các mốc gợi ý và tự nhập"""
    streams = task.get("streams", [])
    if idx < 0 or idx >= len(streams):
        await query.answer("❌ Luồng không hợp lệ.", show_alert=True)
        return

    selected = streams[idx]
    duration = selected.get("duration") or task.get("duration") or 0
    title = task.get("title", "Video")
    presets = generate_cut_presets(duration)

    current_mode = db.get_download_mode()
    is_mp3 = (current_mode == "mp3") or (quality and str(quality).lower() == "mp3")
    media_icon = "🎵" if is_mp3 else "🎬"
    q_badge = " (MP3 192k)" if is_mp3 else (f" ({quality}p)" if quality else "")
    lines = [
        f"✂️ <b>CHỌN THỜI GIAN CẮT{q_badge} — LUỒNG [{idx + 1}]</b>",
        f"{media_icon} <b>{html.escape(title[:55])}</b>",
        f"⏱ <b>Thời lượng gốc:</b> <code>{format_time(duration) if duration > 0 else 'Không rõ'}</code>\n",
        "👇 <b>Bấm chọn nhanh một phân đoạn hoặc tự nhập thời gian:</b>"
    ]

    buttons = []
    preset_rows = []
    q_suffix = f"_{quality}" if quality else ""
    for s_sec, e_sec, label in presets:
        cb_data = f"cut_d_{idx + 1}_{int(s_sec)}_{int(e_sec)}{q_suffix}"
        btn = InlineKeyboardButton(f"⏱ {label}", callback_data=cb_data)
        if len(preset_rows) == 0 or len(preset_rows[-1]) == 2:
            preset_rows.append([btn])
        else:
            preset_rows[-1].append(btn)

    buttons.extend(preset_rows)
    buttons.append([
        InlineKeyboardButton("✏️ Tự nhập thời gian (Start - End)", callback_data=f"cut_c_{idx + 1}")
    ])
    buttons.append([
        InlineKeyboardButton("🔙 Quay lại danh sách tải", callback_data="cut_back")
    ])

    await query.answer()
    try:
        await query.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^cut_d_(\d+)_([\d.]+)_([\d.]+)(?:_(\w+))?$"))
async def cb_cut_download(client: Client, query: CallbackQuery):
    idx = int(query.matches[0].group(1)) - 1
    s_sec = float(query.matches[0].group(2))
    e_sec = float(query.matches[0].group(3))
    quality = query.matches[0].group(4)
    if quality == "None":
        quality = None

    task = SNIFFED_TASKS_BY_MSG.get(query.message.id) or SNIFFED_TASKS.get(query.message.chat.id)
    if not task:
        await query.answer("⚠️ Phiên quét đã hết hạn. Hãy gửi lại link video.", show_alert=True)
        return

    streams = task.get("streams", [])
    if idx < 0 or idx >= len(streams):
        await query.answer("❌ Luồng không hợp lệ.", show_alert=True)
        return

    selected = streams[idx]
    trim_start = format_time(s_sec)
    trim_end = format_time(e_sec)

    current_mode = db.get_download_mode()
    is_audio_only = (current_mode == "mp3") or (quality and str(quality).lower() == "mp3")

    await query.answer(f"✂️ Đã thêm vào hàng đợi đoạn {trim_start} ➔ {trim_end}!", show_alert=False)
    await enqueue_download_job(bot, query.message, task, selected, idx, quality=quality,
                               is_audio_only=is_audio_only, trim_start=trim_start, trim_end=trim_end, reuse_message=True)


@bot.on_callback_query(filters.regex(r"^cut_c_(\d+)$"))
async def cb_cut_custom_guide(client: Client, query: CallbackQuery):
    idx_str = query.matches[0].group(1)
    idx = int(idx_str)

    task = SNIFFED_TASKS_BY_MSG.get(query.message.id) or SNIFFED_TASKS.get(query.message.chat.id)
    title = task.get("title", "Video") if task else "Video"

    guide_text = (
        f"✏️ <b>TỰ NHẬP PHÂN ĐOẠN MUỐN TẢI — LUỒNG [{idx}]</b>\n"
        f"🎬 <b>{html.escape(title[:50])}</b>\n"
        f"──────────────────────\n"
        f"Bạn có thể chọn tải bất kỳ đoạn nào bằng cách:\n\n"
        f"1️⃣ <b>Gửi lệnh /cut:</b>\n"
        f"• <code>/cut 00:10:00 00:25:00</code> (cắt từ 10m đến 25m)\n"
        f"• <code>/cut 10:00 25:00 720p</code> (chọn thêm chất lượng)\n"
        f"• <code>/cut 1h15m 1h45m</code>\n"
        f"• <code>/cut {idx} 00:30:00 01:00:00</code> (chỉ định luồng [{idx}])\n\n"
        f"2️⃣ <b>Reply trực tiếp tin nhắn gốc của video:</b>\n"
        f"• Soạn: <code>10:00 25:00</code> hoặc <code>00:10:00 00:25:00</code>\n\n"
        f"3️⃣ <b>Dùng lệnh /get:</b>\n"
        f"• <code>/get {idx} 720p 00:10:00 00:25:00</code>\n\n"
        f"<i>Bot sẽ chỉ tải đúng đoạn bạn chọn từ xa, tránh download cả video nhiều tiếng!</i>"
    )

    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🔙 Quay lại các đoạn gợi ý L[{idx}]", callback_data=f"cut_m_{idx}")],
        [InlineKeyboardButton("🔙 Quay lại danh sách tải", callback_data="cut_back")]
    ])
    await query.answer()
    try:
        await query.message.edit_text(guide_text, reply_markup=markup)
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^cut_back$"))
async def cb_cut_back(client: Client, query: CallbackQuery):
    task = SNIFFED_TASKS_BY_MSG.get(query.message.id) or SNIFFED_TASKS.get(query.message.chat.id)
    if not task:
        await query.answer("⚠️ Phiên quét đã hết hạn.", show_alert=True)
        return
    text, markup = build_sniff_text_and_markup(task)
    await query.answer()
    try:
        await query.message.edit_text(text, reply_markup=markup)
    except Exception:
        pass



# ==================== MESSAGE COMMAND HANDLERS ====================

async def build_id_info(client: Client, message: Message) -> str:
    """Tạo báo cáo chi tiết ID cho mọi loại chat/kênh/user/forward/reply"""
    try:
        chat = message.chat
        lines = []

        # 1. Nếu có tham số (vd: /id @username hoặc /id https://t.me/username)
        raw_text = getattr(message, "text", "") or getattr(message, "caption", "") or ""
        cmd_parts = raw_text.strip().split() if raw_text else []
        if len(cmd_parts) >= 2:
            query = cmd_parts[1].strip()
            if "t.me/" in query:
                query = query.split("t.me/")[-1].split("/")[0].replace("@", "")
            if query:
                try:
                    target_chat = await client.get_chat(query)
                    c_title = target_chat.title or target_chat.first_name or "N/A"
                    c_type = str(getattr(target_chat, "type", "Unknown")).split(".")[-1].capitalize()
                    return (
                        f"🏷 <b>THÔNG TIN ĐÍCH TÌM KIẾM ({query}):</b>\n"
                        f"──────────────────────\n"
                        f"🆔 <b>Chat ID:</b> <code>{target_chat.id}</code>\n"
                        f"📌 <b>Tiêu đề/Tên:</b> <b>{html.escape(c_title)}</b>\n"
                        f"📂 <b>Loại:</b> <code>{c_type}</code>"
                        + (f"\n🔗 <b>Username:</b> @{target_chat.username}" if getattr(target_chat, "username", None) else "")
                    )
                except Exception as e:
                    lines.append(f"⚠️ <i>Không tra cứu được {html.escape(query)}: {html.escape(str(e))}</i>\n")

        # 2. Kiểm tra nếu có tin nhắn được Reply (Reply Message)
        replied = getattr(message, "reply_to_message", None)
        if replied:
            lines.append("📨 <b>THÔNG TIN TIN NHẮN ĐƯỢC REPLY:</b>")
            f_chat = getattr(replied, "forward_from_chat", None)
            if f_chat:
                f_type = str(getattr(f_chat, "type", "Unknown")).split(".")[-1].capitalize()
                lines.append(f"📢 <b>Kênh/Chat gốc (Forwarded):</b> <code>{f_chat.id}</code> ({html.escape(f_chat.title or 'N/A')}) [<code>{f_type}</code>]")
            f_u = getattr(replied, "forward_from", None)
            if f_u:
                lines.append(f"👤 <b>Người gửi gốc (Forwarded):</b> <code>{f_u.id}</code> ({html.escape(f_u.first_name or '')})")
            r_u = getattr(replied, "from_user", None)
            if r_u:
                lines.append(f"👤 <b>Người gửi tin:</b> <code>{r_u.id}</code> ({html.escape(r_u.first_name or '')})")
            elif getattr(replied, "sender_chat", None):
                s_c = replied.sender_chat
                lines.append(f"📢 <b>Kênh đăng tin:</b> <code>{s_c.id}</code> ({html.escape(s_c.title or '')})")
            lines.append(f"🔢 <b>Message ID:</b> <code>{replied.id}</code>\n")

        # 3. Kiểm tra nếu chính tin nhắn này là Forwarded
        elif getattr(message, "forward_from_chat", None):
            f_chat = message.forward_from_chat
            f_type = str(getattr(f_chat, "type", "Unknown")).split(".")[-1].capitalize()
            lines.append("📢 <b>THÔNG TIN KÊNH/CHAT GỐC (FORWARDED):</b>")
            lines.append(f"🆔 <b>Chat ID:</b> <code>{f_chat.id}</code>")
            lines.append(f"📌 <b>Tiêu đề:</b> <b>{html.escape(f_chat.title or 'N/A')}</b>")
            lines.append(f"📂 <b>Loại:</b> <code>{f_type}</code>")
            if getattr(f_chat, "username", None):
                lines.append(f"🔗 <b>Username:</b> @{f_chat.username}")
            lines.append("")

        # 4. Thông tin chat hiện tại
        chat_type = str(getattr(chat, "type", "Unknown")).split(".")[-1].capitalize()
        chat_title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or "N/A"
        lines.append("🏷 <b>THÔNG TIN CHAT HIỆN TẠI:</b>")
        lines.append(f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>")
        lines.append(f"📌 <b>Tên/Tiêu đề:</b> <b>{html.escape(chat_title)}</b>")
        lines.append(f"📂 <b>Loại chat:</b> <code>{chat_type}</code>")
        if getattr(chat, "username", None):
            lines.append(f"🔗 <b>Username:</b> @{chat.username}")
        if getattr(message, "from_user", None):
            lines.append(f"👤 <b>User ID:</b> <code>{message.from_user.id}</code>")
        topic_id = getattr(message, "message_thread_id", None) or getattr(message, "topic_id", None)
        if topic_id:
            lines.append(f"🧵 <b>Topic ID:</b> <code>{topic_id}</code>")

        return "\n".join(lines)
    except Exception as e:
        return f"🏷 <b>Thông tin Chat ID:</b> <code>{message.chat.id}</code>"


@bot.on_message(filters.command(["id", "chatid", "info"], prefixes=["/", ".", "!"]) | (filters.private & filters.regex(r"(?i)^[/.]?id$")))
async def cmd_get_id(client: Client, message: Message):
    text = await build_id_info(client, message)
    kb = build_reply_keyboard() if message.chat.id in CONTROL_CHATS and getattr(message.chat, "type", None) != ChatType.CHANNEL else None
    try:
        await message.reply_text(text, reply_markup=kb)
    except Exception:
        try:
            await client.send_message(chat_id=message.chat.id, text=text)
        except Exception as e:
            print(f"[cmd_get_id error] {e}", flush=True)


@bot.on_message(filters.private & filters.forwarded)
async def handle_forward_id_in_pm(client: Client, message: Message):
    """Khi người dùng chuyển tiếp (forward) bài từ kênh vào chat riêng của bot, tự động hiển thị ID kênh"""
    if getattr(message, "forward_from_chat", None) or getattr(message, "forward_from", None):
        text = await build_id_info(client, message)
        try:
            await message.reply_text(text)
        except Exception:
            try:
                await client.send_message(chat_id=message.chat.id, text=text)
            except Exception:
                pass


@user.on_message((filters.me | filters.outgoing) & filters.command(["id", "chatid"], prefixes=["/", "."]))
async def user_cmd_get_id(client: Client, message: Message):
    """Cho phép Userbot trả về Chat ID khi bạn gõ /id hoặc .id ở bất kỳ kênh/nhóm nào kể cả khi Bot không có mặt"""
    # Nếu đang trong nhóm điều khiển và dùng /id, Bot sẽ trả lời để tránh trùng lặp
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return
    text = await build_id_info(client, message)
    try:
        await message.edit_text(text)
    except Exception:
        try:
            await message.reply_text(text)
        except Exception:
            try:
                await client.send_message(chat_id=message.chat.id, text=text)
            except Exception as e:
                print(f"[user_cmd_get_id error] {e}", flush=True)


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["start", "help", "menu"]) | filters.regex(r"^❓ Trợ giúp$")))
async def cmd_help(client: Client, message: Message):
    help_text = (
        "🎬 <b>BOT DOWNLOAD VIDEO TELEGRAM PRO (DUAL-ENGINE)</b> 🚀\n"
        "──────────────────────\n"
        "💡 <b>Tính năng mới nâng cấp:</b>\n"
        "1️⃣ <b>Tải song song 2 luồng:</b> Tối ưu tốc độ, chống nghẽn đĩa và upload tuần tự.\n"
        "2️⃣ <b>Poster xịn & Hashtags:</b> Tự động lấy poster bìa gốc làm thumbnail, lọc sạch tiêu đề và gắn #Hashtag tìm kiếm.\n"
        "3️⃣ <b>Tách Audio MP3:</b> Bấm nút <code>🎵 MP3</code> dưới luồng để chỉ tải âm thanh 192k.\n"
        "4️⃣ <b>Chọn đoạn muốn tải (Video dài):</b> Bấm nút <code>✂️ Chọn đoạn</code> hoặc lệnh <code>/cut &lt;start&gt; &lt;end&gt;</code> (vd: <code>/cut 10:00 25:00</code>). Tải trực tiếp phân đoạn từ server, <b>tránh download cả video dài nhiều tiếng</b>!\n"
        "5️⃣ <b>Tùy chọn nơi lưu:</b> Lưu vào Saved Messages hoặc Kênh riêng với <code>/dest</code>.\n"
        "6️⃣ <b>Tăng tốc Aria2c:</b> Tải đa luồng phân đoạn bứt phá băng thông.\n"
        "7️⃣ <b>Kho Cookie Vault:</b> Gửi file <code>cookies.txt</code> hoặc lệnh <code>/set_cookie</code> để vượt rào.\n"
        "──────────────────────\n"
        "🛠 <b>Lệnh nhanh:</b>\n"
        "🎬 <code>/mode [movie|mp3]</code> — Chuyển chế độ Tải Phim hoặc Tải Nhạc MP3\n"
        "✂️ <code>/cut [start] [end]</code> — Chọn đoạn tải (tránh tải cả video dài)\n"
        "📋 <code>/queue</code> — Xem tiến trình và hàng đợi\n"
        "🎯 <code>/dest [id|me]</code> — Cài đặt nơi lưu video\n"
        "🍪 <code>/cookies</code> — Quản lý kho Cookie\n"
        "🛑 <code>/cancel_1</code> — Hủy Job #1 (hoặc bấm nút dưới tin nhắn)\n"
        "🛑 <code>/cancel_all</code> — Hủy toàn bộ hàng đợi\n"
        "📊 <code>/status</code> — Thống kê VPS & Ổ cứng\n"
        "🧹 <code>/clean</code> — Dọn file tạm\n"
        "📜 <code>/log [số_dòng|file]</code> — Xem trực tiếp hoặc tải 500 dòng log gần nhất\n"
        "⚙️ <code>/source</code> — Quản lý Referer chống chặn\n"
        "🔄 <code>/sync_vid [số_lượng]</code> — Quét & forward video từ chat hiện tại ➔ Topic Movie\n"
        "🧠 <code>/anti &lt;prompt&gt;</code> — Ra lệnh cho Antigravity AI code trực tiếp trên VPS\n"
    )
    await message.reply_text(help_text, reply_markup=build_reply_keyboard())


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["dest", "destination"]) | filters.regex(r"^🎯 Nơi lưu$")))
async def cmd_dest(client: Client, message: Message):
    cmd_parts = message.text.strip().split() if message.text else []
    
    # Kiểm tra quyền nếu người dùng thực hiện thay đổi cấu hình nơi lưu
    if len(cmd_parts) >= 2 and not message.text.startswith("🎯"):
        sender_id = message.from_user.id if message.from_user else None
        if sender_id and not is_authorized_admin(sender_id):
            await message.reply_text("⛔ <b>Bạn không có quyền thay đổi cấu hình nơi lưu trữ.</b>")
            return

    # Cú pháp đặt cụ thể topic: /dest movie <id>, /dest mp3 <id>, /dest photo <id>, /dest group <id>
    if len(cmd_parts) >= 3 and not message.text.startswith("🎯"):
        sub_cmd = cmd_parts[1].strip().lower()
        sub_val = cmd_parts[2].strip()
        if sub_cmd in ["movie", "phim"]:
            db.set_topic_destinations(group_id=None, topic_movie=sub_val)
            await message.reply_text(f"✅ Đã đặt Topic Movie ID: <code>{sub_val}</code>", reply_markup=build_reply_keyboard())
            return
        elif sub_cmd in ["mp3", "nhac", "audio"]:
            db.set_topic_destinations(group_id=None, topic_mp3=sub_val)
            await message.reply_text(f"✅ Đã đặt Topic MP3 ID: <code>{sub_val}</code>", reply_markup=build_reply_keyboard())
            return
        elif sub_cmd in ["photo", "anh"]:
            db.set_topic_destinations(group_id=None, topic_photo=sub_val)
            await message.reply_text(f"✅ Đã đặt Topic Photo ID: <code>{sub_val}</code>", reply_markup=build_reply_keyboard())
            return
        elif sub_cmd in ["group", "nhom"]:
            db.set_topic_destinations(group_id=sub_val)
            await message.reply_text(f"✅ Đã đặt Group Cloud ID: <code>{sub_val}</code>", reply_markup=build_reply_keyboard())
            return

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
    topics = db.get_topic_destinations()
    
    topic_info = ""
    m_gid = topics.get("movie_group_id") or topics.get("group_id")
    if topics.get("group_id") or topics.get("movie_group_id"):
        topic_info = (
            f"☁️ <b>CẤU HÌNH TOPIC LƯU TRỮ:</b>\n"
            f"• 🎬 <b>Topic Movie:</b> Nhóm <code>{m_gid}</code> | Topic <code>#{topics.get('topic_movie') or 'Chưa đặt'}</code>\n"
            f"• 🎵 <b>Topic MP3:</b> Nhóm <code>{topics.get('group_id')}</code> | Topic <code>#{topics.get('topic_mp3') or 'Chưa đặt'}</code>\n"
            f"• 🖼 <b>Topic Photo:</b> Nhóm <code>{topics.get('group_id')}</code> | Topic <code>#{topics.get('topic_photo') or 'Chưa đặt'}</code>\n"
            f"──────────────────────\n"
        )

    dest_label = "Saved Messages ('me')" if cur_dest == "me" else f"Kênh/Chat ID: <code>{cur_dest}</code>"
    await message.reply_text(
        f"🎯 <b>NƠI LƯU TRỮ HIỆN TẠI:</b>\n"
        f"──────────────────────\n"
        f"{topic_info}"
        f"📍 <b>Chế độ mặc định chung:</b> {dest_label}\n"
        f"──────────────────────\n"
        f"💡 <b>Lệnh cấu hình:</b>\n"
        f"• Lưu vào Saved Messages: <code>/dest me</code>\n"
        f"• Đổi Topic Movie: <code>/dest movie &lt;topic_id&gt;</code>\n"
        f"• Đổi Topic MP3: <code>/dest mp3 &lt;topic_id&gt;</code>\n"
        f"• Đổi Group Cloud: <code>/dest group &lt;group_id&gt;</code>\n\n"
        f"<i>(Lưu ý: Userbot của bạn phải là thành viên/admin của nhóm để có quyền gửi file)</i>",
        reply_markup=build_reply_keyboard()
    )


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["mode", "switch_mode"]) | filters.regex(r"^🎬 Mode: Phim$") | filters.regex(r"^🎵 Mode: MP3$")))
async def cmd_switch_mode(client: Client, message: Message):
    """Chuyển đổi giữa 2 chế độ: Tải Phim (Movie) và Tải Âm thanh (MP3)"""
    cur_mode = db.get_download_mode()
    parts = message.text.strip().split() if message.text else []

    if len(parts) >= 2 and not message.text.startswith(("🎬", "🎵")):
        target = parts[1].lower()
        if target in ["movie", "phim", "video", "vid"]:
            db.set_download_mode("movie")
            new_mode = "movie"
        elif target in ["mp3", "nhac", "audio", "music"]:
            db.set_download_mode("mp3")
            new_mode = "mp3"
        else:
            await message.reply_text("💡 Cú pháp: <code>/mode movie</code> hoặc <code>/mode mp3</code>")
            return
    else:
        # Đảo ngược chế độ hiện tại khi bấm nút reply keyboard hoặc gõ /mode đơn
        new_mode = "mp3" if cur_mode == "movie" else "movie"
        db.set_download_mode(new_mode)

    if new_mode == "movie":
        await message.reply_text(
            "🎬 <b>ĐÃ CHUYỂN SANG CHẾ ĐỘ: TẢI PHIM (MOVIE MODE)</b>\n"
            "──────────────────────\n"
            "• Tất cả video tải về sẽ lưu thẳng vào <b>Topic Movie</b>.\n"
            "• Giao diện tải tinh gọn chuyên biệt cho Video & Cắt đoạn (Ẩn nút MP3 thừa).",
            reply_markup=build_reply_keyboard()
        )
    else:
        await message.reply_text(
            "🎵 <b>ĐÃ CHUYỂN SANG CHẾ ĐỘ: TẢI NHẠC (MP3 AUDIO MODE)</b>\n"
            "──────────────────────\n"
            "• Tất cả link gửi vào sẽ tự động bóc tách âm thanh 192kbps.\n"
            "• File tải xong tự động lưu thẳng vào <b>Topic MP3</b>.",
            reply_markup=build_reply_keyboard()
        )



# Trạng thái tiến trình đồng bộ video
SYNC_TASK_STATE = {
    "is_running": False,
    "task": None,
    "cancel": False
}


async def execute_sync_video_process(responder_client: Client, message: Message, source_chat_id: int | str):
    """Xử lý đồng bộ video từ bất kỳ cuộc trò chuyện nguồn nào về Topic Movie"""
    global SYNC_TASK_STATE

    cmd_parts = message.text.strip().split() if message.text else []
    if len(cmd_parts) >= 2 and cmd_parts[1].lower() in ["cancel", "stop", "huy"]:
        if SYNC_TASK_STATE["is_running"]:
            SYNC_TASK_STATE["cancel"] = True
            await message.reply_text("🛑 Đã gửi tín hiệu dừng đồng bộ video!")
        else:
            await message.reply_text("ℹ️ Hiện không có tiến trình đồng bộ nào đang chạy.")
        return

    if SYNC_TASK_STATE["is_running"]:
        await message.reply_text("⚠️ Đang có một tiến trình đồng bộ đang chạy dở! Gõ <code>/sync_vid cancel</code> để dừng.")
        return

    topics = db.get_topic_destinations()
    group_id_str = topics.get("group_id")
    topic_movie_str = topics.get("topic_movie")

    if not group_id_str or not topic_movie_str:
        await message.reply_text("❌ Chưa cấu hình Group Cloud hoặc Topic Movie! Vui lòng dùng <code>/dest</code> để kiểm tra.")
        return

    try:
        target_group_id = int(group_id_str)
        target_topic_id = int(topic_movie_str)
    except ValueError:
        await message.reply_text("❌ ID nhóm hoặc Topic không hợp lệ!")
        return

    # Giới hạn số lượng tin nhắn muốn quét (mặc định quét hết 0 hoặc theo số lượng người dùng chỉ định)
    limit = None
    if len(cmd_parts) >= 2:
        try:
            limit = int(cmd_parts[1])
        except ValueError:
            limit = None

    source_title = getattr(message.chat, "title", None) or getattr(message.chat, "first_name", None) or str(source_chat_id)

    status_msg = await message.reply_text(
        f"🔄 <b>BẮT ĐẦU ĐỒNG BỘ VIDEO ➔ TOPIC MOVIE</b>\n"
        f"──────────────────────\n"
        f"📍 <b>Nguồn quét:</b> <b>{html.escape(source_title)}</b> (<code>{source_chat_id}</code>)\n"
        f"👥 <b>Nhóm đích:</b> <code>{target_group_id}</code>\n"
        f"🎬 <b>Topic Movie:</b> <code>{target_topic_id}</code>\n"
        f"⏳ Đang bắt đầu quét lịch sử tin nhắn...",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
        ]])
    )

    async def _run_sync():
        SYNC_TASK_STATE["is_running"] = True
        SYNC_TASK_STATE["cancel"] = False
        scanned_count = 0
        forwarded_count = 0
        error_count = 0
        start_time = time.time()
        last_update = 0.0

        try:
            # 1. Thu thập danh sách ID tin nhắn video từ chat hiện tại
            video_msg_ids = []
            async for msg in user.get_chat_history(source_chat_id, limit=limit or 0):
                if SYNC_TASK_STATE["cancel"]:
                    break
                scanned_count += 1
                if msg.video or (msg.document and msg.document.mime_type and msg.document.mime_type.startswith("video/")):
                    video_msg_ids.append(msg.id)

                if time.time() - last_update > 3.0:
                    last_update = time.time()
                    try:
                        await status_msg.edit_text(
                            f"🔍 <b>Đang quét video từ:</b> <b>{html.escape(source_title)}</b>\n"
                            f"• Đã duyệt: <b>{scanned_count}</b> tin nhắn\n"
                            f"• Tìm thấy: <b>{len(video_msg_ids)}</b> video/phim",
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton("🛑 Dừng quét", callback_data="cancel_sync_saved")
                            ]])
                        )
                    except Exception:
                        pass

            if SYNC_TASK_STATE["cancel"]:
                await status_msg.edit_text(f"🛑 Đã hủy quét sau khi tìm thấy <b>{len(video_msg_ids)}</b> video.")
                return

            if not video_msg_ids:
                await status_msg.edit_text(f"ℹ️ Không tìm thấy video nào trong cuộc trò chuyện <b>{html.escape(source_title)}</b>!")
                return

            # Đảo ngược thứ tự để video cũ gửi trước, video mới gửi sau (giữ đúng timeline)
            video_msg_ids.reverse()
            total_videos = len(video_msg_ids)

            await status_msg.edit_text(
                f"🚀 <b>Bắt đầu chuyển {total_videos} video sang Topic Movie...</b>\n"
                f"⏳ Chờ Userbot thực hiện chuyển tiếp..."
            )

            # Resolve peers
            try:
                to_peer = await user.resolve_peer(target_group_id)
            except Exception:
                chat_obj = await user.get_chat(target_group_id)
                to_peer = await user.resolve_peer(chat_obj.id)

            from_peer = await user.resolve_peer(source_chat_id)

            # Forward theo từng lô 10 tin nhắn
            chunk_size = 10
            for i in range(0, total_videos, chunk_size):
                if SYNC_TASK_STATE["cancel"]:
                    break

                chunk = video_msg_ids[i:i + chunk_size]
                try:
                    await user.invoke(
                        raw.functions.messages.ForwardMessages(
                            to_peer=to_peer,
                            from_peer=from_peer,
                            id=chunk,
                            random_id=[user.rnd_id() for _ in chunk],
                            top_msg_id=target_topic_id,
                            drop_author=False
                        )
                    )
                    forwarded_count += len(chunk)
                except errors.FloodWait as fw:
                    await asyncio.sleep(fw.value + 1)
                    try:
                        await user.invoke(
                            raw.functions.messages.ForwardMessages(
                                to_peer=to_peer,
                                from_peer=from_peer,
                                id=chunk,
                                random_id=[user.rnd_id() for _ in chunk],
                                top_msg_id=target_topic_id,
                                drop_author=False
                            )
                        )
                        forwarded_count += len(chunk)
                    except Exception as err:
                        error_count += len(chunk)
                        print(f"[Sync Forward Error retry] {err}", flush=True)
                except Exception as err:
                    error_count += len(chunk)
                    print(f"[Sync Forward Error] {err}", flush=True)

                now = time.time()
                if now - last_update > 3.0 or forwarded_count == total_videos:
                    last_update = now
                    pct = int(forwarded_count / total_videos * 100)
                    try:
                        await status_msg.edit_text(
                            f"🔄 <b>Đang đồng bộ video sang Topic Movie:</b>\n"
                            f"──────────────────────\n"
                            f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                            f"🎬 <b>Tiến độ:</b> <code>{forwarded_count}/{total_videos}</code> (<b>{pct}%</b>)\n"
                            f"⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                            f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                            ]])
                        )
                    except Exception:
                        pass

                # Tạm dừng nhẹ 1.5 giây giữa các lô để chống FloodWait Telegram
                await asyncio.sleep(1.5)

            elapsed = int(time.time() - start_time)
            cancel_note = " <i>(Đã dừng sớm theo yêu cầu)</i>" if SYNC_TASK_STATE["cancel"] else ""
            await status_msg.edit_text(
                f"✅ <b>HOÀN TẤT ĐỒNG BỘ VIDEO!</b>{cancel_note}\n"
                f"──────────────────────\n"
                f"📍 <b>Nguồn quét:</b> <b>{html.escape(source_title)}</b>\n"
                f"🎬 <b>Tổng video đã chuyển:</b> <code>{forwarded_count}/{total_videos}</code>\n"
                f"⚠️ <b>Thất bại:</b> <code>{error_count}</code>\n"
                f"⏱ <b>Tổng thời gian:</b> <code>{elapsed}s</code>\n"
                f"📂 <b>Đích đến:</b> Supergroup <code>{target_group_id}</code> (Topic #{target_topic_id})"
            )
        except Exception as e:
            await status_msg.edit_text(f"❌ <b>Lỗi khi đồng bộ:</b> {html.escape(str(e))}")
        finally:
            SYNC_TASK_STATE["is_running"] = False
            SYNC_TASK_STATE["task"] = None
            SYNC_TASK_STATE["cancel"] = False

    SYNC_TASK_STATE["task"] = asyncio.create_task(_run_sync())


# 1. Nhận lệnh từ Bot trong các nhóm bot có mặt
@bot.on_message(filters.command(["sync_vid", "sync_video", "sync_saved", "forward_saved", "sync_movie"]))
async def bot_cmd_sync_vid(client: Client, message: Message):
    source_chat = message.chat.id
    # Nếu gõ trong chat riêng với bot mà người dùng muốn đồng bộ Saved Messages
    if message.chat.type == ChatType.PRIVATE:
        cmd_parts = message.text.strip().split() if message.text else []
        if len(cmd_parts) >= 2 and cmd_parts[1].lower() in ["me", "saved"]:
            source_chat = "me"
    await execute_sync_video_process(client, message, source_chat)


# 2. Cho phép gõ trực tiếp qua tài khoản Userbot (.sync_vid hoặc /sync_vid) ở BẤT KỲ nhóm, kênh hay chat riêng nào!
@user.on_message((filters.me | filters.outgoing) & filters.command(["sync_vid", "sync_video", "sync_saved", "sync_movie"], prefixes=["/", "."]))
async def user_cmd_sync_vid(client: Client, message: Message):
    # Nếu ở trong nhóm điều khiển và dùng lệnh "/", Bot UI sẽ đảm nhiệm để có nút Inline Keyboard đẹp
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return
    await execute_sync_video_process(client, message, message.chat.id)


@bot.on_callback_query(filters.regex(r"^cancel_sync_saved$"))
async def cb_cancel_sync_saved(client: Client, callback_query: CallbackQuery):
    global SYNC_TASK_STATE
    if SYNC_TASK_STATE["is_running"]:
        SYNC_TASK_STATE["cancel"] = True
        await callback_query.answer("Đang dừng đồng bộ...", show_alert=True)
    else:
        await callback_query.answer("Không có tiến trình nào đang chạy.", show_alert=False)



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
# Antigravity CLI path resolution (Windows & Linux)
AGY_PATH = None
for _agy_cand in [
    os.path.expanduser("~/.gemini/bin/agy"),
    r"C:\Users\Administrator\.gemini\bin\agy.exe",
    shutil.which("agy")
]:
    if _agy_cand and os.path.exists(_agy_cand):
        AGY_PATH = _agy_cand
        break


def sync_gemini_creds():
    """Đảm bảo token và cấu hình OAuth được đồng bộ nếu chạy trên Windows Service"""
    if os.name != "nt":
        return
    src = r"C:\Users\Administrator\.gemini"
    dst = r"C:\Windows\system32\config\systemprofile\.gemini"
    if os.path.exists(src):
        os.makedirs(dst, exist_ok=True)
        for fname in ["oauth_creds.json", "google_accounts.json", "projects.json", "installation_id", "antigravity_token.json"]:
            s_file = os.path.join(src, fname)
            d_file = os.path.join(dst, fname)
            if os.path.exists(s_file):
                try:
                    shutil.copy2(s_file, d_file)
                except Exception:
                    pass


def ensure_keyring_credential():
    """
    Windows Credential Manager (wincred) lưu token Antigravity dưới target 'gemini:antigravity'
    theo từng tài khoản Windows riêng biệt. Chỉ kích hoạt trên Windows.
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.windll.advapi32

        class CRED_READ(ctypes.Structure):
            _fields_ = [
                ('Flags', wintypes.DWORD),
                ('Type', wintypes.DWORD),
                ('TargetName', wintypes.LPWSTR),
                ('Comment', wintypes.LPWSTR),
                ('LastWritten', wintypes.FILETIME),
                ('CredentialBlobSize', wintypes.DWORD),
                ('CredentialBlob', ctypes.POINTER(ctypes.c_char)),
                ('Persist', wintypes.DWORD),
                ('AttributeCount', wintypes.DWORD),
                ('Attributes', ctypes.c_void_p),
                ('TargetAlias', wintypes.LPWSTR),
                ('UserName', wintypes.LPWSTR),
            ]

        pcred = ctypes.POINTER(CRED_READ)()
        if advapi32.CredReadW('gemini:antigravity', 1, 0, ctypes.byref(pcred)):
            advapi32.CredFree(pcred)
            return True

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ('Flags', wintypes.DWORD),
                ('Type', wintypes.DWORD),
                ('TargetName', wintypes.LPWSTR),
                ('Comment', wintypes.LPWSTR),
                ('LastWritten', wintypes.FILETIME),
                ('CredentialBlobSize', wintypes.DWORD),
                ('CredentialBlob', ctypes.c_char_p),
                ('Persist', wintypes.DWORD),
                ('AttributeCount', wintypes.DWORD),
                ('Attributes', ctypes.c_void_p),
                ('TargetAlias', wintypes.LPWSTR),
                ('UserName', wintypes.LPWSTR),
            ]

        token_paths = [
            r'C:\Windows\system32\config\systemprofile\.gemini\antigravity_token.json',
            r'C:\Users\Administrator\.gemini\antigravity_token.json'
        ]
        data = None
        for p in token_paths:
            if os.path.exists(p):
                try:
                    with open(p, 'rb') as f:
                        data = f.read()
                    if data:
                        break
                except Exception:
                    pass

        if not data:
            return False

        cred = CREDENTIAL()
        cred.Flags = 0
        cred.Type = 1
        cred.TargetName = 'gemini:antigravity'
        cred.Comment = 'Antigravity OAuth Token'
        cred.CredentialBlobSize = len(data)
        cred.CredentialBlob = data
        cred.Persist = 2
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = 'antigravity'

        return bool(advapi32.CredWriteW(ctypes.byref(cred), 0))
    except Exception as e:
        print(f"Error ensuring keyring credential: {e}")
        return False


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command(["anti", "antigravity"]))
async def cmd_antigravity(client: Client, message: Message):
    """
    Kích hoạt Google Antigravity Agentic AI trực tiếp từ Telegram:
    Nhận prompt -> Tự động đọc codebase, viết code, sửa lỗi -> Kiểm tra cú pháp -> Tự động khởi động lại bot.
    """
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ <b>Bạn không có quyền sử dụng lệnh quản trị AI này.</b>")
        return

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
        f"⏳ Antigravity đang phân tích codebase và thực thi (Cấp full quyền sửa code, không giới hạn timeout)..."
    )

    async with ANTIGRAVITY_LOCK:
        start_time = time.time()
        try:
            # Đồng bộ credential giữa Administrator và LocalSystem và nạp Windows Credential Manager
            sync_gemini_creds()
            ensure_keyring_credential()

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

            # Bao bọc prompt với chỉ thị bắt buộc sửa đổi codebase trực tiếp
            full_prompt = (
                "You are an automated software engineer maintaining this Telegram MovieBot project.\n"
                "USER INSTRUCTION / BUG REPORT / FEATURE REQUEST:\n"
                f"{prompt}\n\n"
                "CRITICAL REQUIREMENTS:\n"
                "1. If the user reports an issue or requests a code change/feature/investigation, you must directly inspect AND EDIT/MODIFY the codebase files (e.g. sniffer.py, main.py, downloader.py, config.py, db.py) using file editing tools to solve it.\n"
                "2. Do NOT just explain or investigate without applying code fixes. The user expects actual code changes applied to the repository files unless they explicitly state 'do not modify code'.\n"
                "3. Clean up any temporary scratch files you created before finishing.\n"
                "4. Ensure your changes compile and have no syntax errors."
            )

            # Chạy Antigravity CLI với full quyền sửa đổi code và bypass toàn bộ xác nhận
            proc = await asyncio.create_subprocess_exec(
                AGY_PATH, "-p", full_prompt,
                "--dangerously-skip-permissions",
                "--mode", "accept-edits",
                cwd=config.BASE_DIR,
                env=admin_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            # Chạy tới khi hoàn tất hoặc gặp lỗi (Không giới hạn timeout)
            stdout_data, stderr_data = await proc.communicate()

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

            clean_summary = out_str or err_str or "Đã hoàn thành yêu cầu từ Antigravity."
            if len(clean_summary) > 2500:
                clean_summary = clean_summary[:1200] + "\n...\n" + clean_summary[-1200:]

            # Kiểm tra xem có file nào trong dự án thực sự bị thay đổi hay không
            git_proc = await asyncio.create_subprocess_exec(
                "git", "status", "--porcelain",
                cwd=config.BASE_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            g_out, _ = await git_proc.communicate()
            changed_lines = [line.strip() for line in g_out.decode("utf-8", errors="ignore").splitlines() if line.strip()]

            if not changed_lines:
                # Không có file nào thay đổi -> Chỉ báo cáo kết quả văn bản, không restart service
                await status_msg.edit_text(
                    f"ℹ️ <b>[Antigravity] Kết quả phản hồi (Không có file code nào bị thay đổi):</b>\n"
                    f"⏱ Thời gian: <code>{format_duration(elapsed)}</code>\n\n"
                    f"📋 <b>Chi tiết:</b>\n"
                    f"<code>{html.escape(clean_summary)}</code>\n\n"
                    f"<i>Lưu ý: Do không có file code nào thay đổi, bot giữ nguyên và không khởi động lại.</i>"
                )
                return

            # Kiểm tra an toàn cú pháp (Syntax Check) toàn bộ dự án trước khi áp dụng
            py_bin = sys.executable
            for cand_py in [
                os.path.join(config.BASE_DIR, "venv", "Scripts", "python.exe"),
                os.path.join(config.BASE_DIR, "venv", "bin", "python"),
                os.path.join(config.BASE_DIR, "venv", "bin", "python3"),
            ]:
                if os.path.exists(cand_py):
                    py_bin = cand_py
                    break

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
            changed_files_desc = "\n".join([f"• <code>{html.escape(c)}</code>" for c in changed_lines[:8]])
            if len(changed_lines) > 8:
                changed_files_desc += f"\n• <i>...và {len(changed_lines) - 8} thay đổi khác</i>"

            safe_summary = clean_summary[:1200] if len(clean_summary) > 1200 else clean_summary

            try:
                await status_msg.edit_text(
                    f"🎉 <b>[Antigravity] Đã sửa đổi và cập nhật code thành công!</b>\n"
                    f"⏱ Thời gian thực thi: <code>{format_duration(elapsed)}</code>\n\n"
                    f"📁 <b>Các file đã sửa đổi:</b>\n"
                    f"{changed_files_desc}\n\n"
                    f"📋 <b>Tóm tắt từ Antigravity:</b>\n"
                    f"<code>{html.escape(safe_summary)}</code>\n\n"
                    f"🔄 <b>Dịch vụ MovieBot đang tự động khởi động lại để áp dụng phiên bản mới...</b>"
                )
            except Exception:
                try:
                    await status_msg.edit_text(
                        f"🎉 <b>[Antigravity] Đã sửa đổi và cập nhật code thành công!</b>\n"
                        f"📁 <b>Các file đã sửa đổi:</b>\n"
                        f"{changed_files_desc}\n\n"
                        f"🔄 <b>Dịch vụ MovieBot đang tự động khởi động lại để áp dụng phiên bản mới...</b>"
                    )
                except Exception:
                    pass

            # Khởi động lại service: Windows Service (MovieBot) hoặc Linux systemd (moviebot)
            if os.name == "nt":
                restart_script = (
                    "Start-Sleep -Seconds 2; "
                    "try { Restart-Service -Name 'MovieBot' -Force -ErrorAction SilentlyContinue } catch {}"
                )
                try:
                    subprocess.Popen(
                        ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", restart_script],
                        cwd=config.BASE_DIR,
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                except Exception:
                    pass
            else:
                linux_restart_script = "sleep 2 && (systemctl restart moviebot || systemctl --user restart moviebot || pkill -f 'python.*main.py')"
                try:
                    subprocess.Popen(
                        ["sh", "-c", linux_restart_script],
                        cwd=config.BASE_DIR,
                        start_new_session=True
                    )
                except Exception:
                    pass

            # Thoát tiến trình sau 2.5 giây để nạp lại code mới vào RAM
            asyncio.get_event_loop().call_later(2.5, lambda: os._exit(0))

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
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ <b>Bạn không có quyền dọn dẹp bộ nhớ đĩa hệ thống.</b>")
        return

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

    cleanup_zombie_playwright_browsers()

    freed_mb = cleaned_bytes / (1024 * 1024)
    ans = await message.reply_text(
        f"🧹 <b>Đã dọn dẹp sạch sẽ bộ nhớ đệm và tiến trình browser!</b>\n"
        f"🗑 Đã xóa: <code>{cleaned_count}</code> file rác\n"
        f"💾 Giải phóng đĩa: <code>{freed_mb:.2f} MB</code>\n"
        f"🧠 Đã giải phóng toàn bộ RAM trình duyệt chạy ngầm.\n\n"
        f"🗑 <i>Thông báo này sẽ tự động xóa sau 15 giây.</i>"
    )
    asyncio.create_task(auto_delete_message(ans, delay_seconds=15))


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command(["log", "logs"]))
async def cmd_logs(client: Client, message: Message):
    """Xem trực tiếp các dòng log gần nhất từ bộ nhớ đệm hoặc tải file log"""
    dump_logs_to_file()
    args = message.text.strip().split() if message.text else []
    
    # Nếu muốn tải file log đầy đủ 500 dòng
    if len(args) >= 2 and args[1].lower() in ["file", "doc", "full", "all"]:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 0:
            await message.reply_document(
                document=LOG_FILE,
                caption=f"📋 <b>File Log Runtime (Tối đa 500 dòng gần nhất)</b>\n🕒 <i>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</i>"
            )
        else:
            await message.reply_text("ℹ️ Chưa có dữ liệu log ghi nhận.")
        return

    # Mặc định lấy 30 dòng gần nhất (hoặc theo số lượng user chỉ định)
    lines_count = 30
    if len(args) >= 2:
        try:
            lines_count = min(100, max(5, int(args[1])))
        except ValueError:
            lines_count = 30

    logs_text = get_recent_logs(lines_count)
    if not logs_text.strip():
        await message.reply_text("ℹ️ Bộ đệm log hiện đang trống.")
        return

    # Cắt ngắn nếu vượt quá giới hạn tin nhắn Telegram (4096 ký tự)
    if len(logs_text) > 3800:
        logs_text = "...\n" + logs_text[-3800:]

    header = f"📋 <b>LOG RUNTIME GẦN NHẤT ({lines_count} dòng)</b>\n"
    footer = f"\n──────────────────────\n💡 Gõ <code>/log file</code> để tải file log đầy đủ 500 dòng."
    await message.reply_text(f"{header}<code>{html.escape(logs_text)}</code>{footer}")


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


def generate_cut_presets(duration: float):
    """
    Tạo các dải thời gian gợi ý thông minh dựa trên độ dài video:
    - Video <= 30p: các đoạn 10 phút
    - Video 30p - 90p: các đoạn 15 phút
    - Video 90p - 180p: các đoạn 30 phút
    - Video > 3h: các đoạn 45 phút
    """
    if not duration or duration <= 0:
        return [
            (0, 900, "00:00 - 15:00"),
            (0, 1800, "00:00 - 30:00"),
            (0, 3600, "00:00 - 01:00:00")
        ]

    if duration <= 1800:
        step = 600
    elif duration <= 5400:
        step = 900
    elif duration <= 10800:
        step = 1800
    else:
        step = 2700

    presets = []
    curr = 0
    while curr < duration:
        end = min(curr + step, duration)
        label = f"{format_time(curr)} - {format_time(end)}"
        presets.append((curr, end, label))
        curr = end
        if len(presets) >= 8:
            break
    return presets


def build_sniff_text_and_markup(task: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Tạo nội dung tin nhắn và các nút bấm Inline cho video/audio đã quét"""
    title = task.get("title", "Video")
    duration = task.get("duration", 0)
    file_size = task.get("file_size", 0)
    page_url = task.get("page_url", "")
    streams = task.get("streams", [])

    parsed = urlparse(page_url)
    domain = parsed.netloc
    safe_title = html.escape(title[:60])
    current_mode = db.get_download_mode()

    meta_parts = []
    if duration > 0:
        meta_parts.append(f"⏱ <b>Thời lượng:</b> <code>{format_time(duration)}</code>")

    if current_mode == "mp3":
        if duration > 0:
            mp3_approx_bytes = int(192 * 1000 / 8 * duration)
            meta_parts.append(f"📦 <b>Dung lượng MP3 (192k):</b> <code>~{format_bytes(mp3_approx_bytes)}</code>")
        header_icon = "🎵"
        lines = [f"{header_icon} <b>{safe_title}</b>"]
        if meta_parts:
            lines.append(" | ".join(meta_parts))
        lines.append(f"🌐 <b>Nguồn:</b> <code>{html.escape(domain)}</code>\n")
        lines.append(f"🎵 <b>Tìm thấy {len(streams)} luồng audio khả dụng (Chế độ MP3):</b>\n")
    else:
        if file_size > 0:
            meta_parts.append(f"📦 <b>Dung lượng:</b> <code>~{format_bytes(file_size)}</code>")
        header_icon = "🎬"
        lines = [f"{header_icon} <b>{safe_title}</b>"]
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

        is_stream_audio = s.get("is_audio") or "audio" in s.get("type", "").lower()

        if current_mode == "mp3":
            stream_icon = "🎵"
            lines.append(f"{stream_icon} <b>Luồng [{idx}]</b> (<code>Audio MP3</code>) — <code>{stream_file[:25]}</code>")
            if duration > 0:
                mp3_sz = format_bytes(int(192 * 1000 / 8 * duration))
                lines.append(f"   ▫️ <b>Định dạng:</b> <code>MP3 Audio (192kbps)</code> | <b>Dung lượng:</b> <code>~{mp3_sz}</code>")
            else:
                lines.append("   ▫️ <b>Định dạng:</b> <code>MP3 Audio (192kbps)</code>")
        else:
            stream_icon = "🎵" if is_stream_audio else "📹"
            lines.append(f"{stream_icon} <b>Luồng [{idx}]</b> (<code>{s['type']}</code>) — <code>{stream_file[:25]}</code>")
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

        # Phân chia 2 chế độ riêng biệt: Movie vs MP3
        if current_mode == "mp3":
            # Chế độ MP3 Audio: Chỉ hiển thị nút tải Audio và Cắt Audio
            inline_buttons.append([
                InlineKeyboardButton(f"🎵 Tải MP3 (192k) L[{idx}]", callback_data=f"dl_{idx}_mp3"),
                InlineKeyboardButton(f"✂️ Cắt MP3", callback_data=f"cut_m_{idx}")
            ])
        else:
            # Chế độ Phim (Movie): Tinh gọn, xóa bỏ hoàn toàn nút tải MP3 không cần thiết
            if is_stream_audio:
                # Nếu trang chỉ phát audio mà đang ở mode movie
                inline_buttons.append([
                    InlineKeyboardButton(f"🎵 Tải Audio L[{idx}]", callback_data=f"dl_{idx}_mp3"),
                    InlineKeyboardButton(f"✂️", callback_data=f"cut_m_{idx}")
                ])
            elif qualities and len(qualities) > 1:
                stream_btn_row = [InlineKeyboardButton(f"🌟 L[{idx}] Gốc", callback_data=f"dl_{idx}_best")]
                for q in qualities:
                    stream_btn_row.append(InlineKeyboardButton(f"{q}", callback_data=f"dl_{idx}_{q}"))
                stream_btn_row.append(InlineKeyboardButton(f"✂️", callback_data=f"cut_m_{idx}"))
                inline_buttons.append(stream_btn_row)
            else:
                inline_buttons.append([
                    InlineKeyboardButton(f"🌟 Tải Luồng [{idx}]", callback_data=f"dl_{idx}_best"),
                    InlineKeyboardButton(f"✂️", callback_data=f"cut_m_{idx}")
                ])

    inline_buttons.append([
        InlineKeyboardButton("📋 Xem hàng đợi", callback_data="cmd_queue"),
        InlineKeyboardButton("🛑 Hủy tất cả", callback_data="cancel_all")
    ])

    if current_mode == "mp3":
        lines.append("\n💡 <i>Bạn có thể click trực tiếp các nút bấm bên dưới để tải MP3 ngay!</i>")
    else:
        lines.append("\n💡 <i>Bạn có thể click trực tiếp các nút bấm bên dưới để tải ngay!</i>")
    return "\n".join(lines), InlineKeyboardMarkup(inline_buttons)


SNIFF_SEMAPHORE = None
SNIFF_WAITING_COUNT = 0


def get_sniff_semaphore():
    global SNIFF_SEMAPHORE
    if SNIFF_SEMAPHORE is None:
        SNIFF_SEMAPHORE = asyncio.Semaphore(2)
    return SNIFF_SEMAPHORE


async def process_url(client: Client, message: Message, page_url: str):
    """Phân tích luồng và hiển thị các nút bấm Inline để chọn tải trực tiếp (có Queue & Concurrency Control)"""
    global SNIFF_WAITING_COUNT
    chat_id = message.chat.id
    sem = get_sniff_semaphore()

    status = None
    is_queued = sem.locked()
    if is_queued:
        SNIFF_WAITING_COUNT += 1
        pos = SNIFF_WAITING_COUNT
        try:
            status = await message.reply_text(
                f"⏳ <b>Đang chờ phân tích luồng...</b> (Hàng đợi #{pos})\n"
                f"🛡 <i>Đang có link khác đang xử lý. Link của bạn đã được xếp vào hàng đợi để tránh nghẽn & quá tải RAM.</i>"
            )
        except Exception as e:
            logger.warning(f"Lỗi gửi thông báo hàng đợi sniff: {e}")
            status = None

    acquired = False
    try:
        async with sem:
            acquired = True
            if is_queued:
                SNIFF_WAITING_COUNT = max(0, SNIFF_WAITING_COUNT - 1)

            current_mode = db.get_download_mode()
            if current_mode == "mp3":
                analyzing_text = (
                    "🎵 <b>Đang phân tích và trích xuất nguồn MP3 / Âm thanh...</b>\n"
                    "⚡ Tự động tối ưu hóa tốc độ trích xuất nhạc..."
                )
            else:
                analyzing_text = (
                    "🌐 <b>Đang phân tích và bắt luồng video...</b>\n"
                    "⚡ Tự động tối ưu hóa tốc độ tải trang..."
                )

            if status:
                try:
                    await status.edit_text(analyzing_text)
                except Exception:
                    pass
            else:
                try:
                    status = await message.reply_text(analyzing_text)
                except Exception as e:
                    logger.error(f"Lỗi gửi tin nhắn sniff: {e}")
                    return

            try:
                result = await asyncio.wait_for(sniff_video_streams(page_url, timeout_sec=20), timeout=30.0)
            except asyncio.TimeoutError:
                logger.warning(f"Timeout khi quét link: {page_url}")
                fail_msg = await status.edit_text(
                    "⏱ <b>Thời gian phân tích link vượt quá giới hạn (30s).</b>\n"
                    "💡 Trang web phản hồi quá chậm hoặc chặn bot quét luồng.\n\n"
                    "🗑 <i>Thông báo này sẽ tự động xóa sau 20 giây.</i>"
                )
                asyncio.create_task(auto_delete_message(fail_msg or status, delay_seconds=20))
                return
            except Exception as e:
                logger.error(f"Lỗi khi quét link {page_url}: {e}")
                fail_msg = await status.edit_text(
                    f"❌ <b>Lỗi khi phân tích luồng:</b>\n<code>{html.escape(str(e)[:250])}</code>\n\n"
                    "🗑 <i>Thông báo này sẽ tự động xóa sau 20 giây.</i>"
                )
                asyncio.create_task(auto_delete_message(fail_msg or status, delay_seconds=20))
                return
            streams = result.get("streams", []) if isinstance(result, dict) else result
            title = result.get("title", "Video") if isinstance(result, dict) else "Video"
            duration = result.get("duration", 0) if isinstance(result, dict) else 0
            file_size = result.get("file_size", 0) if isinstance(result, dict) else 0

            if not streams:
                if current_mode == "mp3":
                    fail_msg = await status.edit_text(
                        "❌ <b>Không tìm thấy nguồn âm thanh / video nào để tách MP3.</b>\n"
                        "💡 Vui lòng kiểm tra lại link hoặc trang có yêu cầu đăng nhập/CAPTCHA.\n\n"
                        "🗑 <i>Thông báo này sẽ tự động xóa sau 30 giây.</i>"
                    )
                else:
                    fail_msg = await status.edit_text(
                        "❌ <b>Không tìm thấy luồng phát video khả dụng nào.</b>\n"
                        "💡 Vui lòng kiểm tra lại link hoặc trang có yêu cầu đăng nhập/CAPTCHA.\n\n"
                        "🗑 <i>Thông báo này sẽ tự động xóa sau 30 giây.</i>"
                    )
                asyncio.create_task(auto_delete_message(fail_msg or status, delay_seconds=30))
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

            text, markup = build_sniff_text_and_markup(task_data)
            await status.edit_text(text, reply_markup=markup)
    finally:
        if is_queued and not acquired:
            SNIFF_WAITING_COUNT = max(0, SNIFF_WAITING_COUNT - 1)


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
                               trim_start: str = None, trim_end: str = None,
                               reuse_message: bool = False,
                               part_index: int = 1, total_parts: int = 1):
    """Tạo DownloadJob và đưa vào hàng đợi song song thông minh"""
    global JOB_COUNTER
    chat_id = message.chat.id
    JOB_COUNTER += 1
    job_id = JOB_COUNTER

    current_mode = db.get_download_mode()
    if not is_audio_only:
        is_audio_only = (current_mode == "mp3") or (quality and str(quality).lower() == "mp3")

    media_icon = "🎵" if is_audio_only else "🎬"
    stream_icon = "🎵" if is_audio_only else "📹"

    if is_audio_only:
        q_label = " định dạng <b>Audio MP3 (192k)</b>"
        dur = selected.get("duration") or task.get("duration") or 0
        sz_text = format_bytes(int(192 * 1000 / 8 * dur)) if dur > 0 else None
        size_info = f" (<code>~{sz_text}</code>)" if sz_text else ""
    elif quality:
        q_label = f" chất lượng <b>{quality}p</b>"
        quality_sizes = selected.get("quality_sizes") or {}
        q_key = f"{quality}p"
        sz = quality_sizes.get(q_key) or (format_bytes(selected.get("file_size")) if selected.get("file_size") else None)
        size_info = f" (<code>~{sz}</code>)" if sz else ""
    else:
        q_label = " chất lượng <b>tốt nhất (gốc)</b>"
        quality_sizes = selected.get("quality_sizes") or {}
        q_key = (selected.get("qualities") or [""])[0]
        sz = quality_sizes.get(q_key) or (format_bytes(selected.get("file_size")) if selected.get("file_size") else None)
        size_info = f" (<code>~{sz}</code>)" if sz else ""

    page_title = task.get("title", "Video")
    part_badge = f" [Đoạn {part_index}/{total_parts}]" if total_parts > 1 else ""

    trim_info = ""
    if trim_start and trim_end:
        s_sec = parse_time_to_seconds(trim_start)
        e_sec = parse_time_to_seconds(trim_end)
        seg_dur = (e_sec - s_sec) if (s_sec is not None and e_sec is not None and e_sec > s_sec) else 0
        dur_info = f" ({format_duration(seg_dur)})" if seg_dur > 0 else ""
        trim_info = f"\n✂️ Cắt phân đoạn{part_badge}: <code>{trim_start} -> {trim_end}</code>{dur_info}"

    active_count = len([j for j in ACTIVE_JOBS.values() if not j.is_cancelled() and j.state != "COMPLETED"])
    queued_count = sum(1 for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled())

    cancel_markup = get_job_cancel_markup(job_id)

    if active_count < MAX_CONCURRENT_DOWNLOADS:
        status_text = (
            f"⚡ <b>[Job #{job_id}] Kích hoạt tải ngay (Slot {active_count + 1}/{MAX_CONCURRENT_DOWNLOADS})!</b>\n"
            f"{media_icon} <b>{html.escape(page_title[:50])}</b>{part_badge}\n"
            f"{stream_icon} Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}{trim_info}\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )
    else:
        status_text = (
            f"📥 <b>[Job #{job_id}] Đã thêm vào hàng đợi!</b> (Vị trí chờ: <b>#{queued_count + 1}</b>)\n"
            f"{media_icon} <b>{html.escape(page_title[:50])}</b>{part_badge}\n"
            f"{stream_icon} Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}{trim_info}\n"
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
        trim_end=trim_end,
        part_index=part_index,
        total_parts=total_parts
    )
    ALL_JOBS[job_id] = job

    # Nếu được kích hoạt từ nút bấm Inline, chuyển đổi trực tiếp tin nhắn sniffing thành tin nhắn Job (không tạo thêm tin nhắn mới)
    if reuse_message and message:
        try:
            await message.edit_text(status_text, reply_markup=cancel_markup)
            status_msg = message
        except Exception:
            status_msg = await message.reply_text(status_text, reply_markup=cancel_markup)
    else:
        status_msg = await message.reply_text(status_text, reply_markup=cancel_markup)
        # Nếu lệnh được reply từ tin nhắn sniff cũ, tự động dọn tin nhắn sniff cũ sau 2s để tránh rác
        if getattr(message, "reply_to_message", None) and message.reply_to_message.id in SNIFFED_TASKS_BY_MSG:
            asyncio.create_task(auto_delete_message(message.reply_to_message, delay_seconds=2))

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


def parse_multi_cut_parameters(text: str, num_streams: int = 1) -> tuple:
    """
    Phân tích một hoặc nhiều phân đoạn cắt từ văn bản người dùng.
    Hỗ trợ các định dạng cực kỳ linh hoạt:
    - /cut 20p00 40p50 720
    - 10p00 20p00, 35p00 45p30
    - 10p00-20p00, 35p00-45p30 720
    - 10:00 20:00; 35:00 45:30
    - 1 10p00 20p00, 35p00 45p30 720
    - 10p00 20p00, 35p00 45p30 mp3
    - Xuống dòng:
      10p00 20p00
      35p00 45p30
    Trả về: (idx, segments_list, global_quality, is_audio_only, error_msg)
    trong đó segments_list = [{"start": s_sec, "end": e_sec, "quality": q}, ...]
    """
    clean_text = text.strip() if text else ""
    if clean_text.startswith("/cut"):
        clean_text = re.sub(r"^/cut(?:@\w+)?\s*", "", clean_text).strip()

    if not clean_text:
        return None, [], None, False, "EMPTY"

    is_audio_only = False
    global_quality = None
    idx = 0

    has_delimiter = any(d in clean_text for d in (",", ";", "\n"))

    if has_delimiter:
        raw_parts = [p.strip() for p in re.split(r"[,;\n]+", clean_text) if p.strip()]
    else:
        raw_parts = [clean_text]

    # Quét nhanh tìm stream index (nếu số đầu tiên là 1..num_streams đứng riêng)
    first_part_tokens = raw_parts[0].split()
    if first_part_tokens and first_part_tokens[0].isdigit() and len(first_part_tokens[0]) <= 2:
        val = int(first_part_tokens[0])
        if 1 <= val <= num_streams:
            idx = val - 1
            raw_parts[0] = " ".join(first_part_tokens[1:])

    cleaned_parts = []
    for part in raw_parts:
        tokens = part.split()
        rem_tokens = []
        for tok in tokens:
            t_low = tok.lower().strip(",;()")
            if t_low in ("mp3", "audio", "nhac", "sound"):
                is_audio_only = True
                continue
            if re.match(r"^(?:2160|1440|1080|720|480|360|240)p?$", t_low):
                global_quality = t_low.replace("p", "")
                continue
            if t_low in ("4k", "2k", "fhd", "hd", "sd"):
                q_map = {"4k": "2160", "2k": "1440", "fhd": "1080", "hd": "720", "sd": "480"}
                global_quality = q_map.get(t_low)
                continue
            rem_tokens.append(tok)
        if rem_tokens:
            cleaned_parts.append(" ".join(rem_tokens))

    segments = []

    if has_delimiter:
        for p_idx, part in enumerate(cleaned_parts, start=1):
            norm = re.sub(r"([^\s])\s*[-–—~]\s*([^\s])", r"\1 \2", part)
            norm = re.sub(r"\s+to\s+", " ", norm, flags=re.IGNORECASE)

            p_times = []
            for tok in norm.split():
                parsed = parse_time_to_seconds(tok)
                if parsed is not None:
                    p_times.append(parsed)

            if len(p_times) < 2:
                return None, [], None, False, f"Đoạn #{p_idx} (<code>{part}</code>) thiếu mốc thời gian bắt đầu hoặc kết thúc!"

            s_sec, e_sec = p_times[0], p_times[1]
            if s_sec >= e_sec:
                return None, [], None, False, f"Đoạn #{p_idx} (<code>{format_time(s_sec)} ➔ {format_time(e_sec)}</code>): Thời gian bắt đầu phải nhỏ hơn kết thúc!"

            segments.append({"start": s_sec, "end": e_sec, "quality": global_quality})
    else:
        single_str = cleaned_parts[0] if cleaned_parts else ""
        norm = re.sub(r"([^\s])\s*[-–—~]\s*([^\s])", r"\1 \2", single_str)
        norm = re.sub(r"\s+to\s+", " ", norm, flags=re.IGNORECASE)

        all_times = []
        for tok in norm.split():
            parsed = parse_time_to_seconds(tok)
            if parsed is not None:
                all_times.append(parsed)

        if len(all_times) < 2:
            return None, [], None, False, "Vui lòng cung cấp cả thời gian bắt đầu và kết thúc!\nVí dụ: <code>/cut 20p00 40p50 720</code> hoặc <code>/cut 10p00 20p00, 35p00 45p30</code>"

        if len(all_times) % 2 != 0:
            return None, [], None, False, f"Số lượng mốc thời gian bị lẻ ({len(all_times)} mốc). Mỗi đoạn cần 1 cặp bắt đầu và kết thúc!"

        for i in range(0, len(all_times), 2):
            s_sec = all_times[i]
            e_sec = all_times[i + 1]
            seg_num = (i // 2) + 1
            if s_sec >= e_sec:
                return None, [], None, False, f"Đoạn #{seg_num} (<code>{format_time(s_sec)} ➔ {format_time(e_sec)}</code>): Thời gian bắt đầu phải nhỏ hơn kết thúc!"
            segments.append({"start": s_sec, "end": e_sec, "quality": global_quality})

    if not segments:
        return None, [], None, False, "Không tìm thấy đoạn thời gian hợp lệ nào để cắt."

    return idx, segments, global_quality, is_audio_only, None


def parse_cut_parameters(text: str, num_streams: int = 1) -> tuple:
    """Tương thích ngược: phân tích 1 đoạn đầu tiên."""
    idx, segs, quality, is_audio_only, err = parse_multi_cut_parameters(text, num_streams)
    if err:
        return None, None, None, None, False, err
    s_sec = segs[0]["start"]
    e_sec = segs[0]["end"]
    return idx, s_sec, e_sec, quality, is_audio_only, None


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command("cut"))
async def cmd_cut(client: Client, message: Message):
    chat_id = message.chat.id
    task = None
    if message.reply_to_message and message.reply_to_message.id in SNIFFED_TASKS_BY_MSG:
        task = SNIFFED_TASKS_BY_MSG[message.reply_to_message.id]
    elif chat_id in SNIFFED_TASKS:
        task = SNIFFED_TASKS[chat_id]

    if not task:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi link video trước rồi dùng lệnh /cut.")
        return

    streams = task.get("streams", [])
    if not streams:
        await message.reply_text("❌ Không có luồng khả dụng.")
        return

    idx, segments, quality, is_audio_only, err = parse_multi_cut_parameters(message.text, len(streams))

    if err == "EMPTY":
        duration = task.get("duration", 0)
        dur_str = f" (Độ dài: <code>{format_time(duration)}</code>)" if duration > 0 else ""
        await message.reply_text(
            f"💡 <b>Cú pháp cắt phân đoạn video{dur_str}:</b>\n"
            f"• <code>/cut &lt;start&gt; &lt;end&gt; [chất lượng]</code> (Cắt 1 đoạn)\n"
            f"  Ví dụ: <code>/cut 20p00 40p50 720</code> hoặc <code>/cut 10:00 25:00 1080p</code>\n"
            f"• <code>/cut &lt;start1&gt; &lt;end1&gt;, &lt;start2&gt; &lt;end2&gt; [chất lượng]</code> (<b>Cắt NHIỀU đoạn cùng lúc</b>)\n"
            f"  Ví dụ: <code>/cut 10p00 20p00, 35p00 45p30 720</code>\n"
            f"• <code>/cut &lt;start1-end1&gt;, &lt;start2-end2&gt;</code>\n"
            f"  Ví dụ: <code>/cut 10p00-20p00, 35p00-45p30</code>\n"
            f"• <code>/cut &lt;start1&gt; &lt;end1&gt;, &lt;start2&gt; &lt;end2&gt; mp3</code> (Tách Audio MP3 nhiều đoạn)\n"
            f"• <code>/cut &lt;luồng&gt; &lt;start&gt; &lt;end&gt; [chất lượng]</code>\n"
            f"  Ví dụ: <code>/cut 1 20p00 40p50 720</code>\n\n"
            f"👉 <i>Mẹo: Bạn có thể <b>Reply trực tiếp tin nhắn video</b> rồi gõ thẳng:</i>\n"
            f"<code>10p00 20p00, 35p00 45p30</code> mà không cần gõ lệnh!\n"
            f"⚡ <i>Hệ thống tự động tải song song tối đa và xếp hàng đợi an toàn bộ nhớ.</i>"
        )
        return

    if err:
        await message.reply_text(f"❌ {err}")
        return

    selected = streams[idx]
    total_segs = len(segments)

    if total_segs > 1:
        try:
            await message.reply_text(
                f"⚡ <b>Đã tiếp nhận {total_segs} phân đoạn cần cắt!</b>\n"
                f"🚀 Đang đưa vào hàng đợi: tối đa {MAX_CONCURRENT_DOWNLOADS} đoạn tải song song, các đoạn tiếp theo tự động xếp hàng để đảm bảo an toàn bộ nhớ RAM & đĩa."
            )
        except Exception:
            pass

    for s_i, seg in enumerate(segments, start=1):
        s_sec = seg["start"]
        e_sec = seg["end"]
        q = seg.get("quality") or quality
        trim_start = format_time(s_sec)
        trim_end = format_time(e_sec)
        await enqueue_download_job(client, message, task, selected, idx, quality=q,
                                   is_audio_only=is_audio_only, trim_start=trim_start, trim_end=trim_end,
                                   part_index=s_i, total_parts=total_segs)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.reply & ~filters.command(["cut", "get", "anti", "sync_vid", "dest", "source", "clean", "status", "queue", "cookies"]))
async def handle_time_range_reply(client: Client, message: Message):
    if not message.reply_to_message or message.reply_to_message.id not in SNIFFED_TASKS_BY_MSG:
        return

    raw_text = (message.text or "").strip()
    if not raw_text:
        return

    task = SNIFFED_TASKS_BY_MSG[message.reply_to_message.id]
    streams = task.get("streams", [])
    if not streams:
        return

    idx, segments, quality, is_audio_only, err = parse_multi_cut_parameters(raw_text, len(streams))
    if err:
        # Nếu không phải cú pháp cắt thời gian hợp lệ, bỏ qua để không cản trở chat thông thường
        return

    selected = streams[idx]
    total_segs = len(segments)

    if total_segs > 1:
        try:
            await message.reply_text(
                f"⚡ <b>Đã tiếp nhận {total_segs} phân đoạn cần cắt!</b>\n"
                f"🚀 Đang đưa vào hàng đợi: tối đa {MAX_CONCURRENT_DOWNLOADS} đoạn tải song song, các đoạn tiếp theo tự động xếp hàng để đảm bảo an toàn bộ nhớ RAM & đĩa."
            )
        except Exception:
            pass

    for s_i, seg in enumerate(segments, start=1):
        s_sec = seg["start"]
        e_sec = seg["end"]
        q = seg.get("quality") or quality
        trim_start = format_time(s_sec)
        trim_end = format_time(e_sec)
        await enqueue_download_job(client, message, task, selected, idx, quality=q,
                                   is_audio_only=is_audio_only, trim_start=trim_start, trim_end=trim_end,
                                   part_index=s_i, total_parts=total_segs)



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

        target_stream_url = job.stream_info["url"]
        if job.quality and job.stream_info.get("quality_urls"):
            q_clean = job.quality.lower().strip()
            q_with_p = q_clean if q_clean.endswith("p") else f"{q_clean}p"
            q_without_p = q_clean.rstrip("p")
            q_urls = job.stream_info["quality_urls"]
            matched_url = q_urls.get(q_with_p) or q_urls.get(q_without_p)
            if matched_url:
                target_stream_url = matched_url

        file_paths, downloaded_title = await current_loop.run_in_executor(
            None,
            download_stream,
            target_stream_url,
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

        # Lấy địa chỉ lưu trữ cấu hình (Supergroup Topic Vault hoặc Saved Messages/Kênh riêng)
        vault_topics = db.get_topic_destinations()
        group_id_val = vault_topics.get("group_id")
        movie_gid_val = vault_topics.get("movie_group_id") or group_id_val

        target_dest = "me"
        target_thread_id = None
        dest_title = "Saved Messages"

        if not job.is_audio_only and vault_topics.get("topic_movie"):
            try:
                target_thread_id = int(vault_topics["topic_movie"])
            except ValueError:
                target_thread_id = None
            try:
                target_dest = int(movie_gid_val)
            except ValueError:
                target_dest = movie_gid_val
            dest_title = f"Topic Movie #{target_thread_id}"
        elif job.is_audio_only and vault_topics.get("topic_mp3") and group_id_val:
            try:
                target_thread_id = int(vault_topics["topic_mp3"])
            except ValueError:
                target_thread_id = None
            try:
                target_dest = int(group_id_val)
            except ValueError:
                target_dest = group_id_val
            dest_title = f"Topic MP3 #{target_thread_id}"
        elif group_id_val:
            try:
                target_dest = int(group_id_val)
            except ValueError:
                target_dest = group_id_val
            dest_title = f"Nhóm Cloud ({target_dest})"
        else:
            raw_dest = db.get_upload_destination() or "me"
            try:
                target_dest = int(raw_dest)
            except ValueError:
                target_dest = raw_dest
            dest_title = "Saved Messages" if str(target_dest) == "me" else f"Kênh/Chat ({target_dest})"

        job.state = "WAITING_UPLOAD"
        media_icon = "🎵" if job.is_audio_only else "🎬"
        try:
            await job.status_msg.edit_text(
                f"⏳ <b>[Job #{job.job_id}] Tải về máy chủ hoàn tất!</b>\n"
                f"{media_icon} <b>{html.escape(final_title[:50])}</b>\n"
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

            trim_badge = ""
            if job.trim_start and job.trim_end:
                if job.total_parts > 1:
                    clean_title = f"{clean_title} [Đoạn {job.part_index}/{job.total_parts}: {job.trim_start} - {job.trim_end}]"
                    trim_badge = f"\n✂️ <b>Phân đoạn [{job.part_index}/{job.total_parts}]:</b> <code>{job.trim_start} ➔ {job.trim_end}</code>"
                else:
                    clean_title = f"{clean_title} [{job.trim_start} - {job.trim_end}]"
                    trim_badge = f"\n✂️ <b>Phân đoạn:</b> <code>{job.trim_start} ➔ {job.trim_end}</code>"
                hashtags = f"{hashtags} #CatDoan"

            for idx, file_path in enumerate(file_paths, start=1):
                if is_cancelled():
                    raise DownloadCancelledException()

                part_suffix = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""
                tracker = UploadTracker(job.status_msg, job_id=job.job_id, cancel_check=is_cancelled, dest_title=dest_title, is_audio=job.is_audio_only)

                if job.is_audio_only:
                    duration = int(get_media_duration(file_path) or 0)
                    caption = f"{hashtags}{trim_badge}\n🔗 <code>{html.escape(source_url)}</code>{part_suffix}"
                    parsed_u = urlparse(source_url)
                    performer = parsed_u.netloc or "Audio"
                    audio_thumb = created_thumb if (created_thumb and os.path.exists(created_thumb)) else None

                    safe_filename = re.sub(r'[\\/*?:"<>|]', '_', clean_title).strip()
                    if part_suffix:
                        safe_filename = f"{safe_filename}{part_suffix}"
                    audio_filename = f"{safe_filename}.mp3"

                    upload_kwargs = {
                        "chat_id": target_dest,
                        "audio": file_path,
                        "caption": caption,
                        "title": clean_title[:60],
                        "performer": performer,
                        "duration": duration,
                        "thumb": audio_thumb,
                        "file_name": audio_filename,
                        "progress": tracker.callback
                    }
                    if target_thread_id is not None:
                        upload_kwargs["reply_to_message_id"] = target_thread_id
                    try:
                        await user.send_audio(**upload_kwargs)
                    except Exception as e:
                        if "reply_to_message_id" in upload_kwargs:
                            logger.warning(f"Lỗi gửi audio vào topic #{target_thread_id}: {e}. Thử gửi trực tiếp vào nhóm...")
                            upload_kwargs.pop("reply_to_message_id", None)
                            await user.send_audio(**upload_kwargs)
                        else:
                            raise
                else:
                    duration, width, height = get_video_metadata(file_path)
                    if not created_thumb:
                        created_thumb = generate_thumbnail(file_path, job.thumb_path, duration)
                    caption = f"🎬 <b>{html.escape(clean_title)}</b>{trim_badge}\n{hashtags}\n🔗 <code>{html.escape(source_url)}</code>{part_suffix}"

                    safe_video_name = re.sub(r'[\\/*?:"<>|]', '_', clean_title).strip()
                    if part_suffix:
                        safe_video_name = f"{safe_video_name}{part_suffix}"
                    video_filename = f"{safe_video_name}.mp4"

                    upload_kwargs = {
                        "chat_id": target_dest,
                        "video": file_path,
                        "caption": caption,
                        "duration": duration,
                        "width": width,
                        "height": height,
                        "thumb": created_thumb,
                        "file_name": video_filename,
                        "supports_streaming": True,
                        "progress": tracker.callback
                    }
                    if target_thread_id is not None:
                        upload_kwargs["reply_to_message_id"] = target_thread_id
                    try:
                        await user.send_video(**upload_kwargs)
                    except Exception as e:
                        if "reply_to_message_id" in upload_kwargs:
                            logger.warning(f"Lỗi gửi video vào topic #{target_thread_id}: {e}. Thử gửi trực tiếp vào nhóm...")
                            upload_kwargs.pop("reply_to_message_id", None)
                            await user.send_video(**upload_kwargs)
                        else:
                            raise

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

            trim_done_line = ""
            if job.trim_start and job.trim_end:
                if job.total_parts > 1:
                    trim_done_line = f"✂️ <b>Phân đoạn [{job.part_index}/{job.total_parts}]:</b> <code>{job.trim_start} ➔ {job.trim_end}</code>\n"
                else:
                    trim_done_line = f"✂️ <b>Phân đoạn:</b> <code>{job.trim_start} ➔ {job.trim_end}</code>\n"

            media_icon = "🎵" if job.is_audio_only else "🎬"
            await job.status_msg.edit_text(
                f"🎉 <b>[Job #{job.job_id}] Đã lưu thành công vào {dest_title}!</b>\n"
                f"{media_icon} <b>{html.escape(clean_title)}</b>\n"
                f"{trim_done_line}"
                f"🏷 {hashtags}\n"
                f"📦 Dung lượng: <code>{size_text}</code> | <code>{len(file_paths)} file</code>\n"
                f"{total_time_text}\n"
                f"🔗 Nguồn: <code>{html.escape(source_url)}</code>\n\n"
                f"🗑 <i>Thông báo này sẽ tự động xóa sau 30 giây để tránh trôi tin nhắn.</i>",
                reply_markup=None
            )
            asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=30))

    except (asyncio.CancelledError, DownloadCancelledException):
        job.state = "CANCELLED"
        elapsed = time.time() - job.created_at
        try:
            await job.status_msg.edit_text(
                f"🛑 <b>[Job #{job.job_id}] Đã bị hủy bỏ thành công.</b>\n"
                f"🎬 <b>{html.escape(job.page_title[:50])}</b>\n"
                f"⏱ Đã chạy: <code>{format_duration(elapsed)}</code>\n\n"
                f"🗑 <i>Thông báo này sẽ tự động xóa sau 15 giây.</i>",
                reply_markup=None
            )
            asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=15))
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
                f"👉 Bạn có thể thử lại hoặc chọn luồng khác.\n\n"
                f"🗑 <i>Thông báo lỗi này sẽ tự động xóa sau 60 giây.</i>",
                reply_markup=None
            )
            asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=60))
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


async def send_startup_notification():
    """Gửi thông báo ngắn gọn mỗi lần bot khởi động thành công vào kênh"""
    try:
        now_str = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

        # Thu thập thông số VPS nhanh gọn
        vps_details = []
        if psutil:
            try:
                cpu_pct = psutil.cpu_percent(interval=0.3)
                mem = psutil.virtual_memory()
                vps_details.append(f"CPU: {cpu_pct}% | RAM: {mem.percent}%")
            except Exception:
                pass

        try:
            _, _, free_b = shutil.disk_usage(config.BASE_DIR)
            vps_details.append(f"Ổ trống: {format_bytes(free_b)}")
        except Exception:
            pass

        extra_info = f"\n📊 <code>{' | '.join(vps_details)}</code>" if vps_details else ""

        text = (
            f"🚀 <b>[MovieBot] Bot đã khởi động thành công!</b> 🟢\n"
            f"⏱ <b>Thời gian:</b> <code>{now_str}</code>"
            f"{extra_info}\n\n"
            f"✨ <i>Hệ thống sẵn sàng nhận link hoặc lệnh điều khiển.</i>"
        )

        target_chat = config.CONTROL_GROUP_ID
        try:
            await bot.send_message(chat_id=target_chat, text=text, reply_markup=build_reply_keyboard())
        except Exception:
            try:
                await user.send_message(chat_id=target_chat, text=text)
            except Exception as e:
                print(f"[Startup Notify Error] {e}", flush=True)

    except Exception as e:
        print(f"[send_startup_notification] {e}", flush=True)


async def main():
    sync_gemini_creds()
    ensure_keyring_credential()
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

    cleanup_zombie_playwright_browsers()

    await bot.start()
    await user.start()
    asyncio.create_task(queue_worker_loop())
    print("Dual-Engine Movie Vault is fully running (Max 2 Parallel Downloads + Sequential Upload)!")
    await send_startup_notification()
    await idle()
    await bot.stop()
    await user.stop()
    try:
        await PlaywrightPool.close()
    except Exception:
        pass


if __name__ == "__main__":
    bot.run(main())