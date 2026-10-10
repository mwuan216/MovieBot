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

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message, ReplyKeyboardMarkup, KeyboardButton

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

app = Client(
    "my_movie_vault",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    parse_mode=ParseMode.HTML,
    workers=10
)

ALLOWED_CHAT_FILTER = filters.me & filters.chat(config.CONTROL_GROUP_ID)

# Quản lý phiên quét và tiến trình đang chạy
SNIFFED_TASKS = {}       # chat_id -> {'page_url': str, 'title': str, 'streams': list}
ACTIVE_RUNNING_JOBS = {} # chat_id -> {'async_task': asyncio.Task, 'cancel_flag': bool, 'prefix': str}
BOT_START_TIME = time.time()

# Bàn phím điều khiển nhanh hiển thị dưới thanh chat Telegram
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [KeyboardButton("📊 Trạng thái"), KeyboardButton("🛑 Dừng tác vụ")],
        [KeyboardButton("🧹 Dọn rác"), KeyboardButton("⚙️ Nguồn Referer"), KeyboardButton("❓ Trợ giúp")]
    ],
    resize_keyboard=True
)


class UploadTracker:
    def __init__(self, message: Message, cancel_check=None):
        self.message = message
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

        try:
            await self.message.edit_text(
                f"📤 <b>Đang tải lên Saved Messages...</b>\n"
                f"<code>{bar}</code>\n"
                f"📊 Đã gửi: <code>{cur_mb:.1f} MB</code> / <code>{tot_mb:.1f} MB</code>\n"
                f"⚡ Tốc độ: <code>{speed_mb:.2f} MB/s</code> | ⏱ Còn lại: <code>{eta_str}</code>\n"
                f"👉 Chạm <code>/stop</code> để copy lệnh hủy."
            )
        except Exception:
            pass


@app.on_message(filters.me & filters.command("id"))
async def cmd_get_id(client: Client, message: Message):
    await message.reply_text(
        f"🏷 <b>Thông tin Chat ID:</b>\n<code>{message.chat.id}</code>",
        reply_markup=MAIN_KEYBOARD
    )


@app.on_message(ALLOWED_CHAT_FILTER & (filters.command(["start", "help", "menu"]) | filters.regex(r"^❓ Trợ giúp$")))
async def cmd_help(client: Client, message: Message):
    help_text = (
        "🎬 <b>BOT DOWNLOAD VIDEO TELEGRAM PRO</b> 🚀\n"
        "──────────────────────\n"
        "💡 <b>Cách sử dụng siêu tiện lợi:</b>\n"
        "1️⃣ <b>Dán link trực tiếp:</b> Chỉ cần gửi link video/phim vào nhóm này.\n"
        "   <i>(Hoặc dùng lệnh <code>/save &lt;URL&gt;</code>)</i>\n"
        "2️⃣ <b>Chọn chất lượng (Chạm 1-chạm vào lệnh để COPY):</b>\n"
        "   • <code>/dl_1_best</code> — 🌟 Bản Gốc nét nhất\n"
        "   • <code>/dl_1_1080p</code> — 🔵 Full HD 1080p\n"
        "   • <code>/dl_1_720p</code> — 🟢 HD 720p (Khuyên dùng)\n"
        "   • <code>/dl_1_480p</code> — 🟡 SD 480p (Tải nhanh)\n"
        "3️⃣ <b>Tự động tối ưu:</b> Tự động tạo Thumbnail, trích xuất metadata và lưu an toàn vào <b>Saved Messages</b>!\n"
        "──────────────────────\n"
        "🛠 <b>Các phím chức năng nhanh (Chạm để COPY):</b>\n"
        "🛑 <b>Dừng tác vụ:</b> <code>/stop</code> hoặc bấm nút bên dưới\n"
        "📊 <b>Trạng thái:</b> <code>/status</code> để xem thống kê VPS\n"
        "🧹 <b>Dọn rác:</b> <code>/clean</code> dọn sạch file tạm\n"
        "⚙️ <b>Referer:</b> <code>/source</code> để quản lý nguồn chống chặn\n"
    )
    await message.reply_text(help_text, reply_markup=MAIN_KEYBOARD)


@app.on_message(ALLOWED_CHAT_FILTER & (filters.command(["stop", "cancel"]) | filters.regex(r"^🛑 Dừng tác vụ$")))
async def cmd_stop_or_cancel(client: Client, message: Message):
    """Dừng ngay quá trình đang Download / Upload hoặc xóa danh sách quét"""
    chat_id = message.chat.id
    stopped_anything = False

    if chat_id in ACTIVE_RUNNING_JOBS:
        job = ACTIVE_RUNNING_JOBS[chat_id]
        job["cancel_flag"] = True
        task = job.get("async_task")
        if task and not task.done():
            task.cancel()
        stopped_anything = True

    if chat_id in SNIFFED_TASKS:
        SNIFFED_TASKS.pop(chat_id, None)
        stopped_anything = True

    if stopped_anything:
        await message.reply_text(
            "🛑 <b>Đã gửi tín hiệu dừng và dọn dẹp tiến trình thành công.</b>",
            reply_markup=MAIN_KEYBOARD
        )
    else:
        await message.reply_text(
            "ℹ️ Không có tác vụ hay phiên quét nào đang hoạt động.",
            reply_markup=MAIN_KEYBOARD
        )


@app.on_message(ALLOWED_CHAT_FILTER & (filters.command("status") | filters.regex(r"^📊 Trạng thái$")))
async def cmd_status(client: Client, message: Message):
    """Hiển thị thống kê tải video và tài nguyên máy chủ VPS"""
    chat_id = message.chat.id
    stats = db.get_download_stats(chat_id)
    today_count = stats["today_count"]
    today_size_str = format_bytes(stats["today_bytes"])
    total_count = stats["total_count"]
    total_size_str = format_bytes(stats["total_bytes"])

    # Disk usage
    total, used, free = shutil.disk_usage(config.BASE_DIR)
    free_gb = free / (1024 ** 3)
    total_gb = total / (1024 ** 3)

    # RAM & CPU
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

    active_tasks = len(ACTIVE_RUNNING_JOBS)

    status_text = (
        "📊 <b>THỐNG KÊ TẢI & TÀI NGUYÊN VPS</b>\n"
        "──────────────────────\n"
        f"📅 <b>Hôm nay:</b> <code>{today_count} video</code> ({today_size_str})\n"
        f"🏆 <b>Tổng cộng đã tải:</b> <code>{total_count} video</code> ({total_size_str})\n"
        "──────────────────────\n"
        f"💻 <b>CPU Usage:</b> {cpu_str}\n"
        f"🧠 <b>RAM:</b> {ram_str}\n"
        f"💾 <b>Ổ cứng trống:</b> <code>{free_gb:.1f} GB</code> / <code>{total_gb:.1f} GB</code>\n"
        f"⚡ <b>Tác vụ đang tải:</b> <code>{active_tasks}</code>\n"
        "──────────────────────\n"
        "🟢 <b>VPS hoạt động ổn định 24/24</b>"
    )
    await message.reply_text(status_text, reply_markup=MAIN_KEYBOARD)


@app.on_message(ALLOWED_CHAT_FILTER & (filters.command("clean") | filters.regex(r"^🧹 Dọn rác$")))
async def cmd_clean(client: Client, message: Message):
    """Dọn dẹp các file rác dở dang trong downloads và ffmpeg_temp"""
    cleaned_count = 0
    cleaned_bytes = 0

    target_dirs = [config.DOWNLOAD_DIR, config.FFMPEG_TEMP_DIR]
    for d in target_dirs:
        if not os.path.exists(d):
            continue
        for f in os.listdir(d):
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
        f"💾 Giải phóng: <code>{freed_mb:.2f} MB</code>",
        reply_markup=MAIN_KEYBOARD
    )


@app.on_message(ALLOWED_CHAT_FILTER & (filters.command("source") | filters.regex(r"^⚙️ Nguồn Referer$")))
async def cmd_source(client: Client, message: Message):
    """Quản lý danh sách Referer Headers trong database"""
    user_id = message.from_user.id if message.from_user else message.chat.id
    args = message.command if hasattr(message, "command") and message.command else []

    if len(args) >= 2:
        subcmd = args[1].lower()
        if subcmd == "add" and len(args) >= 4:
            alias = args[2]
            ref_url = args[3]
            db.add_source(user_id, alias, ref_url)
            await message.reply_text(
                f"✅ Đã thêm nguồn <b>{html.escape(alias)}</b> với referer: <code>{html.escape(ref_url)}</code>"
            )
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
            "💡 <b>Cú pháp thêm nguồn (Chạm để copy):</b>\n"
            "<code>/source add &lt;tên_gợi_nhớ&gt; &lt;url_referer&gt;</code>\n"
            "<i>(Ví dụ: <code>/source add missav https://missav.ws/</code>)</i>"
        )
    else:
        lines = ["⚙️ <b>DANH SÁCH NGUỒN REFERER ĐÃ LƯU:</b>\n"]
        for s in sources:
            active_badge = " [🟢 Đang dùng]" if s["is_active"] else ""
            safe_alias = html.escape(s['alias'])
            safe_ref = html.escape(s['referer_url'])
            lines.append(f"• <b>{safe_alias}</b>{active_badge}\n  ↳ <code>{safe_ref}</code>")
        lines.append("\n💡 <b>Lệnh thao tác (Chạm để copy):</b>")
        first_alias = html.escape(sources[0]['alias'])
        lines.append(f"• Kích hoạt: <code>/source use {first_alias}</code>")
        lines.append("• Thêm mới: <code>/source add &lt;tên&gt; &lt;url&gt;</code>")
        lines.append(f"• Xóa nguồn: <code>/source del {first_alias}</code>")
        text = "\n".join(lines)

    await message.reply_text(text, reply_markup=MAIN_KEYBOARD)


async def process_url(client: Client, message: Message, page_url: str):
    """Xử lý phân tích và bắt luồng video từ đường dẫn URL"""
    chat_id = message.chat.id

    # Hủy tác vụ cũ nếu đang chạy
    if chat_id in ACTIVE_RUNNING_JOBS:
        ACTIVE_RUNNING_JOBS[chat_id]["cancel_flag"] = True
        task = ACTIVE_RUNNING_JOBS[chat_id].get("async_task")
        if task and not task.done():
            task.cancel()

    if chat_id in SNIFFED_TASKS:
        SNIFFED_TASKS.pop(chat_id, None)

    status = await message.reply_text(
        "🌐 <b>Đang phân tích và bắt luồng video...</b>\n"
        "⚡ Tự động tối ưu hóa tốc độ tải trang...",
        reply_markup=MAIN_KEYBOARD
    )

    result = await sniff_video_streams(page_url)
    streams = result.get("streams", []) if isinstance(result, dict) else result
    title = result.get("title", "Video") if isinstance(result, dict) else "Video"

    if not streams:
        await status.edit_text(
            "❌ <b>Không tìm thấy luồng phát video khả dụng nào.</b>\n"
            "💡 Vui lòng kiểm tra lại đường link hoặc trang web có yêu cầu đăng nhập/CAPTCHA."
        )
        return

    # Lưu lại phiên quét
    SNIFFED_TASKS[chat_id] = {
        "page_url": page_url,
        "title": title,
        "streams": streams,
        "created_at": time.time()
    }


    parsed = urlparse(page_url)
    domain = parsed.netloc
    safe_title = html.escape(title[:60])

    lines = [
        f"🎬 <b>{safe_title}</b>\n",
        f"🌐 <b>Nguồn:</b> <code>{html.escape(domain)}</code>\n",
        f"📦 <b>Tìm thấy {len(streams)} luồng khả dụng:</b>\n"
    ]

    for idx, s in enumerate(streams, start=1):
        parsed_s = urlparse(s['url'])
        stream_file = html.escape(parsed_s.path.split('/')[-1] or "stream")
        qualities = s.get("qualities") or []
        lines.append(f"📹 <b>Luồng [{idx}]</b> (<code>{s['type']}</code>) — <code>{stream_file[:25]}</code>")

        if qualities and len(qualities) > 1:
            lines.append(f"  ├ 🌟 <code>/dl_{idx}_best</code> — Bản Gốc (Nét nhất)")
            for q_idx, q in enumerate(qualities):
                badge = "🔵" if "1080" in q else ("🟢" if "720" in q else ("🟡" if "480" in q else "⚪"))
                is_last = (q_idx == len(qualities) - 1)
                tree_branch = "  └" if is_last else "  ├"
                lines.append(f"{tree_branch} {badge} <code>/dl_{idx}_{q}</code> — {q}")
            lines.append("")
        elif qualities and len(qualities) == 1:
            q = qualities[0]
            lines.append(f"  └ 🌟 <code>/dl_{idx}_best</code> — Bản Gốc ({q})\n")
        else:
            lines.append(f"  └ 🌟 <code>/dl_{idx}_best</code> — Tải bản gốc\n")

    lines.append("🛑 <code>/stop</code> — Hủy bỏ tác vụ")
    lines.append("💡 <i>Chạm 1-chạm vào lệnh <code>/dl_...</code> để copy nhanh!</i>")


    await status.edit_text("\n".join(lines))


@app.on_message(ALLOWED_CHAT_FILTER & filters.command("save"))
async def cmd_save(client: Client, message: Message):
    urls = re.findall(r"https?://[^\s]+", message.text)
    if not urls:
        await message.reply_text("💡 Cú pháp: <code>/save &lt;URL_trang_web_chứa_video&gt;</code>", reply_markup=MAIN_KEYBOARD)
        return
    await process_url(client, message, urls[0])


@app.on_message(ALLOWED_CHAT_FILTER & filters.regex(r"^https?://[^\s]+"))
async def cmd_direct_url(client: Client, message: Message):
    """Tính năng Smart Link Detection: Nhận diện link trực tiếp không cần gõ lệnh /save"""
    urls = re.findall(r"https?://[^\s]+", message.text)
    if urls:
        await process_url(client, message, urls[0])


@app.on_message(ALLOWED_CHAT_FILTER & filters.regex(r"^/(?:dl|get)_(\d+)(?:_(\w+))?"))
async def cmd_one_tap_download(client: Client, message: Message):
    """Xử lý lệnh tải nhanh 1-chạm: /dl_1_best, /dl_1_720p, /get_1, v.v."""
    chat_id = message.chat.id
    if chat_id not in SNIFFED_TASKS:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi link video trước.", reply_markup=MAIN_KEYBOARD)
        return

    match = re.match(r"^/(?:dl|get)_(\d+)(?:_(\w+))?", message.text)
    if not match:
        return

    idx_str = match.group(1)
    quality_str = match.group(2)

    idx = int(idx_str) - 1
    task = SNIFFED_TASKS[chat_id]
    if time.time() - task.get("created_at", time.time()) > 1800:
        await message.reply_text(
            "⚠️ <b>Phiên quét đã quá 30 phút!</b>\n"
            "Token phát của video có thể đã hết hạn trên server nguồn. Vui lòng gửi lại link để lấy luồng mới nhất.",
            reply_markup=MAIN_KEYBOARD
        )
        return

    streams = task["streams"]
    if idx < 0 or idx >= len(streams):
        await message.reply_text(f"❌ Số thứ tự không hợp lệ (1 đến {len(streams)})!")
        return

    selected = streams[idx]

    quality = quality_str.lower().replace("p", "").strip() if quality_str else None
    if quality == "best":
        quality = None

    q_label = f" chất lượng <b>{quality}p</b>" if quality else " chất lượng <b>tốt nhất (gốc)</b>"
    status = await message.reply_text(f"⏳ Đang kết nối luồng <b>[{idx + 1}]</b> với{q_label}...")

    t = asyncio.create_task(run_pipeline(client, status, selected, chat_id, quality, task.get("title"), task.get("page_url")))
    ACTIVE_RUNNING_JOBS.setdefault(chat_id, {})["async_task"] = t



@app.on_message(ALLOWED_CHAT_FILTER & filters.command("get"))
async def cmd_get(client: Client, message: Message):
    """Tương thích ngược lệnh /get <số> [chất lượng]"""
    chat_id = message.chat.id
    if chat_id not in SNIFFED_TASKS:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi link video trước.", reply_markup=MAIN_KEYBOARD)
        return

    if len(message.command) < 2:
        await message.reply_text(
            "💡 Cú pháp: <code>/get &lt;số&gt;</code> hoặc <code>/get &lt;số&gt; &lt;độ_phân_giải&gt;</code>\n"
            "(Ví dụ: <code>/get 1</code> hoặc <code>/get 1 720</code>)"
        )
        return

    task = SNIFFED_TASKS[chat_id]
    if time.time() - task.get("created_at", time.time()) > 1800:
        await message.reply_text(
            "⚠️ <b>Phiên quét đã quá 30 phút!</b>\n"
            "Token phát của video có thể đã hết hạn trên server nguồn. Vui lòng gửi lại link để lấy luồng mới nhất.",
            reply_markup=MAIN_KEYBOARD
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
    if len(message.command) >= 3:
        quality = message.command[2].lower().replace("p", "").strip()
        if quality == "best":
            quality = None

    q_label = f" chất lượng <b>{quality}p</b>" if quality else " chất lượng <b>tốt nhất (gốc)</b>"
    status = await message.reply_text(f"⏳ Đang kết nối luồng <b>[{idx + 1}]</b> với{q_label}...")

    t = asyncio.create_task(run_pipeline(client, status, selected, chat_id, quality, task.get("title"), task.get("page_url")))
    ACTIVE_RUNNING_JOBS.setdefault(chat_id, {})["async_task"] = t


async def run_pipeline(client: Client, status_msg: Message, stream_info: dict, chat_id: int, quality: str = None, page_title: str = None, page_url: str = None):

    current_loop = asyncio.get_running_loop()
    file_paths = []
    file_prefix = f"vid_{status_msg.id}_{int(time.time())}"
    thumb_path = os.path.join(config.DOWNLOAD_DIR, f"thumb_{status_msg.id}.jpg")

    job_info = {"cancel_flag": False, "prefix": file_prefix}
    ACTIVE_RUNNING_JOBS[chat_id] = job_info

    def is_cancelled():
        return job_info["cancel_flag"]

    def sync_progress_callback(text_to_show):
        async def edit_coro():
            try:
                await status_msg.edit_text(text_to_show)
            except Exception:
                pass
        asyncio.run_coroutine_threadsafe(edit_coro(), current_loop)

    try:
        user_id = chat_id
        referer = stream_info.get("referer", "")
        if not referer or referer == stream_info.get("url"):
            referer = db.get_best_referer(user_id, stream_info["url"])

        file_paths, downloaded_title = await current_loop.run_in_executor(
            None,
            download_stream,
            stream_info["url"],
            referer,
            stream_info.get("origin", ""),
            stream_info.get("cookie", ""),
            file_prefix,
            config.DOWNLOAD_DIR,
            sync_progress_callback,
            is_cancelled,
            quality
        )

        if is_cancelled():
            raise DownloadCancelledException()

        final_title = page_title or downloaded_title or "Video"
        total_parts = len(file_paths)

        for idx, file_path in enumerate(file_paths, start=1):
            if is_cancelled():
                raise DownloadCancelledException()

            part_suffix = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""
            file_size_mb = os.path.getsize(file_path) / (1024 * 1024)

            # Trích xuất metadata và thumbnail
            duration, width, height = get_video_metadata(file_path)
            created_thumb = generate_thumbnail(file_path, thumb_path, duration)

            tracker = UploadTracker(status_msg, cancel_check=is_cancelled)
            source_url = page_url or stream_info.get("referer") or stream_info.get("url")
            caption = f"{source_url}{part_suffix}"

            await client.send_video(

                chat_id="me",
                video=file_path,
                caption="",
                duration=duration,
                width=width,
                height=height,
                thumb=created_thumb,
                supports_streaming=True,
                progress=tracker.callback
            )

        total_bytes_downloaded = sum(os.path.getsize(fp) for fp in file_paths if os.path.exists(fp))
        try:
            db.record_download(chat_id, final_title, total_bytes_downloaded)
        except Exception:
            pass

        size_text = format_bytes(total_bytes_downloaded)
        await status_msg.edit_text(
            f"🎉 <b>Đã lưu thành công vào Saved Messages!</b>\n"
            f"🎬 <b>{html.escape(final_title)}</b>\n"
            f"📦 Dung lượng: <code>{size_text}</code> | <code>{len(file_paths)} file</code>\n\n"
            f"💡 Bạn có thể tiếp tục chọn luồng khác hoặc gửi link mới.",
            reply_markup=MAIN_KEYBOARD
        )

    except (asyncio.CancelledError, DownloadCancelledException):
        await status_msg.edit_text(
            "🛑 <b>Tiến trình tải/upload đã bị hủy bỏ thành công.</b>",
            reply_markup=MAIN_KEYBOARD
        )

    except Exception as e:
        import traceback
        full_tb = traceback.format_exc()
        print(f"Pipeline error for chat {chat_id}:\n{full_tb}", flush=True)

        lines = [line.strip() for line in full_tb.splitlines() if line.strip()]
        # Lọc bỏ các dòng caret (^^^^) của Python 3.11+ để lấy thông tin lỗi thực tế
        clean_lines = [l for l in lines if not l.startswith("^")]
        if len(clean_lines) >= 2:
            error_detail = f"{clean_lines[-2]}\n{clean_lines[-1]}"
        elif clean_lines:
            error_detail = clean_lines[-1]
        else:
            error_detail = repr(e)

        clean_err = html.escape(re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', error_detail))
        hint = ""
        if "403" in clean_err or "token" in clean_err.lower():
            hint = "\n💡 <i>Gợi ý: Lỗi 403 thường do token của video đã hết hạn trên server nguồn. Hãy gửi lại link trang web để bot lấy luồng mới nhất!</i>\n"

        await status_msg.edit_text(
            f"❌ <b>Luồng này gặp sự cố:</b>\n<code>{clean_err[:350]}</code>{hint}\n"
            f"👉 Bạn có thể thử chọn luồng khác hoặc chạm <code>/stop</code> để copy lệnh hủy.",
            reply_markup=MAIN_KEYBOARD
        )


    finally:
        # Dọn dẹp các file vừa tải
        for f in file_paths:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

        # Dọn thumbnail
        if os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass

        # Dọn các file tạm liên quan
        pattern = os.path.join(config.DOWNLOAD_DIR, f"{file_prefix}*")
        for temp_f in glob.glob(pattern):
            try:
                os.remove(temp_f)
            except Exception:
                pass

        ACTIVE_RUNNING_JOBS.pop(chat_id, None)


if __name__ == "__main__":
    print("Userbot Movie Vault is starting...")
    # Tự động dọn rác dở dang lúc khởi động
    for d in [config.DOWNLOAD_DIR, config.FFMPEG_TEMP_DIR]:
        if os.path.exists(d):
            for item in os.listdir(d):
                p = os.path.join(d, item)
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except Exception:
                    pass
    app.run()