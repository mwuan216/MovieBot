import asyncio
import os
import re
import html
import time
import shutil
from datetime import datetime
from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)

import config
import db
from downloader import format_bytes
from sniffer import cleanup_zombie_playwright_browsers

try:
    import psutil
except ImportError:
    psutil = None

from modules.core import (
    bot,
    user,
    CONTROL_CHATS,
    ALLOWED_GROUP_FILTER,
    MAX_CONCURRENT_DOWNLOADS,
    get_max_concurrent_downloads,
    ACTIVE_JOBS,
    ALL_JOBS
)
from modules.helpers import (
    is_authorized_admin,
    build_reply_keyboard,
    build_inline_menu_markup,
    build_id_info,
    auto_delete_message,
    register_bot_commands,
    delete_bot_commands
)
from modules.jobs import (
    cancel_specific_job,
    stop_or_cancel_all,
    send_queue_status,
    MIN_FREE_DISK_GB
)
from modules.logger import LOG_FILE, dump_logs_to_file, get_recent_logs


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


HELP_TEXT = (
    "🎬 <b>MOVIEBOT PRO — BẢNG ĐIỀU KHIỂN TRỰC QUAN</b> 🚀\n"
    "──────────────────────\n"
    "✨ <b>TƯƠNG TÁC HOÀN TOÀN BẰNG GIAO DIỆN BUTTON (KHÔNG CẦN GÕ LỆNH):</b>\n\n"
    "• 🔍 <b>Tìm phim nhanh:</b> Bấm nút và gửi trực tiếp tên phim (tự động nhận diện)\n"
    "• 🎛 <b>Studio Lọc Phim:</b> Bộ lọc kết hợp Năm + Quốc gia + Thể loại + Nguồn API\n"
    "• 🔥 <b>Phim mới hot:</b> Duyệt danh sách phim mới nhất, xem tập & tải trực tiếp\n"
    "• ⚡ <b>Công tắc chuyển đổi 1 chạm:</b>\n"
    "   ↳ Chế độ tải: <code>Tuần tự (1 job)</code> ⮀ <code>Song song (2 job)</code>\n"
    "   ↳ Bộ Uploader: <code>Bot Engine (~8MB/s)</code> ⮀ <code>Userbot cá nhân</code>\n"
    "   ↳ Nguồn phim: <code>KKPhim (Khuyên dùng)</code> ⮀ <code>VSMov (Đa chất lượng)</code>\n"
    "   ↳ Định dạng tải: <code>Tải Video (Phim)</code> ⮀ <code>Tải Nhạc (MP3)</code>\n"
    "• 🔄 <b>Đồng bộ phim (Sync):</b> Tùy chọn giữ nguyên bài viết hoặc chỉ giữ lại tag\n"
    "• 📋 <b>Quản lý Hàng đợi:</b> Xem tiến trình tải, hủy từng job hoặc hủy tất cả bằng nút\n"
    "• 🎯 <b>Nơi lưu trữ:</b> 1 chạm chuyển đổi giữa Saved Messages hoặc Group Cloud\n"
    "──────────────────────\n"
    "👇 <i>Chạm vào các nút bấm bên dưới để điều khiển ngay:</i>"
)


def build_dest_inline_markup() -> InlineKeyboardMarkup:
    """Nút bấm chọn nhanh nơi lưu trữ trực quan - Không cần gõ lệnh"""
    cur_dest = db.get_upload_destination()
    is_me = (cur_dest == "me")
    badge_me = "🔘 " if is_me else "⚪ "
    badge_cloud = "🔘 " if not is_me else "⚪ "

    topics = db.get_topic_destinations()
    m_gid = topics.get("movie_group_id") or topics.get("group_id") or ""

    buttons = [
        [
            InlineKeyboardButton(f"{badge_me}Lưu vào Saved Messages ('me')", callback_data="dest_set:me")
        ]
    ]
    if m_gid:
        buttons.append([
            InlineKeyboardButton(f"{badge_cloud}Lưu về Group Cloud ({m_gid})", callback_data="dest_set:group")
        ])
    buttons.append([
        InlineKeyboardButton("🔙 Quay lại Menu chính", callback_data="menu_help")
    ])
    return InlineKeyboardMarkup(buttons)


def generate_dest_text() -> str:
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
    return (
        f"🎯 <b>NƠI LƯU TRỮ HIỆN TẠI:</b>\n"
        f"──────────────────────\n"
        f"{topic_info}"
        f"📍 <b>Chế độ mặc định chung:</b> {dest_label}\n"
        f"──────────────────────\n"
        f"👇 <i>Bấm nút bên dưới để chuyển nhanh nơi lưu trữ:</i>"
    )

@bot.on_callback_query(filters.regex(r"^dest_set:(me|group)$"))
async def cb_dest_set_quick(client: Client, query: CallbackQuery):
    choice = query.matches[0].group(1)
    if choice == "me":
        db.set_upload_destination("me")
        await query.answer("✅ Đã chuyển nơi lưu về: Saved Messages ('me')", show_alert=True)
    elif choice == "group":
        topics = db.get_topic_destinations()
        m_gid = topics.get("movie_group_id") or topics.get("group_id")
        if m_gid:
            db.set_upload_destination(str(m_gid))
            await query.answer(f"✅ Đã chuyển nơi lưu về Group Cloud: {m_gid}", show_alert=True)
        else:
            await query.answer("⚠️ Chưa cấu hình Group Cloud ID!", show_alert=True)

    dest_text = generate_dest_text()
    dest_markup = build_dest_inline_markup()
    try:
        await query.message.edit_text(dest_text, reply_markup=dest_markup)
    except Exception:
        pass


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["start", "help", "menu"]) | filters.regex(r"^❓ Trợ giúp$")))
async def cmd_help(client: Client, message: Message):
    await message.reply_text(HELP_TEXT, reply_markup=build_inline_menu_markup())


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["dest", "destination"]) | filters.regex(r"^🎯 Nơi lưu$")))
async def cmd_dest(client: Client, message: Message):
    cmd_parts = message.command if hasattr(message, "command") and message.command else (message.text.strip().split() if message.text else [])
    is_btn_click = bool(message.text and message.text.startswith("🎯"))
    
    if len(cmd_parts) >= 2 and not is_btn_click:
        sender_id = message.from_user.id if message.from_user else None
        if sender_id and not is_authorized_admin(sender_id):
            await message.reply_text("⛔ <b>Bạn không có quyền thay đổi cấu hình nơi lưu trữ.</b>")
            return

    if len(cmd_parts) >= 3 and not is_btn_click:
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

    if len(cmd_parts) >= 2 and not is_btn_click:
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

    dest_text = generate_dest_text()
    await message.reply_text(dest_text, reply_markup=build_reply_keyboard())


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["mode", "switch_mode"]) | filters.regex(r"^🎬 Mode: Phim$") | filters.regex(r"^🎵 Mode: MP3$")))
async def cmd_switch_mode(client: Client, message: Message):
    cur_mode = db.get_download_mode()
    parts = message.command if hasattr(message, "command") and message.command else (message.text.strip().split() if message.text else [])
    is_btn_click = bool(message.text and message.text.startswith(("🎬", "🎵")))

    if len(parts) >= 2 and not is_btn_click:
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


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["uploader", "engine", "switch_uploader"]) | filters.regex(r"^(🚀 Up: Bot|👤 Up: User)$")))
async def cmd_uploader(client: Client, message: Message):
    parts = message.command if hasattr(message, "command") and message.command else (message.text.strip().split() if message.text else [])
    is_btn_click = bool(message.text and message.text.startswith(("🚀", "👤")))

    if len(parts) >= 2 and not is_btn_click:
        target = parts[1].lower().strip()
        if target in ["bot", "botfather", "fast", "mtproto"]:
            db.set_uploader_engine("bot")
            new_engine = "bot"
        elif target in ["user", "userbot", "account", "acc", "slow"]:
            db.set_uploader_engine("user")
            new_engine = "user"
        elif target in ["switch", "toggle"]:
            new_engine = db.toggle_uploader_engine()
        else:
            await message.reply_text("💡 Cú pháp: <code>/uploader bot</code> hoặc <code>/uploader user</code> (hoặc gõ <code>/uploader</code> để chuyển đổi)")
            return
    else:
        new_engine = db.toggle_uploader_engine()

    if new_engine == "bot":
        await message.reply_text(
            "🚀 <b>ĐÃ CHUYỂN CÔNG CỤ UPLOAD: BOT ENGINE (MTProto Direct)</b>\n"
            "──────────────────────\n"
            "• <b>Tốc độ:</b> Cực nhanh (<b>~6 – 10 MB/s</b>), không bị dính FloodWait 15s mỗi 9MB như user.\n"
            "• <b>Giới hạn file:</b> Hỗ trợ file lên tới <b>2000 MB (2 GB)</b>.\n"
            "• <b>Lưu ý:</b> Nếu bạn chọn gửi vào <code>Saved Messages (me)</code>, hệ thống sẽ tự động dùng Userbot (vì Bot không thể gửi vào Saved Messages của bạn).",
            reply_markup=build_reply_keyboard()
        )
    else:
        await message.reply_text(
            "👤 <b>ĐÃ CHUYỂN CÔNG CỤ UPLOAD: USERBOT (Tài khoản cá nhân)</b>\n"
            "──────────────────────\n"
            "• <b>Tốc độ:</b> ~0.5 – 0.6 MB/s (Telegram DC áp đặt rate-limit FloodWait ~15s mỗi đợt 9MB chunk cho user free).\n"
            "• <b>Giới hạn file:</b> 2000 MB (hoặc 4000 MB nếu tài khoản có Telegram Premium).\n"
            "• <b>Mục đích:</b> Dùng để so sánh trực tiếp tốc độ hoặc upload vào Saved Messages cá nhân.",
            reply_markup=build_reply_keyboard()
        )



def generate_cookies_text() -> str:
    cookies_path = os.path.join(config.BASE_DIR, "cookies.txt")
    if os.path.exists(cookies_path) and os.path.getsize(cookies_path) > 0:
        sz = os.path.getsize(cookies_path)
        mtime = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(cookies_path)))
        with open(cookies_path, "r", encoding="utf-8", errors="ignore") as f:
            valid_lines = [l for l in f if l.strip() and not l.startswith("#")]
        return (
            f"🍪 <b>KHO COOKIE (COOKIE VAULT)</b>\n"
            f"──────────────────────\n"
            f"🟢 <b>Trạng thái:</b> Đã kích hoạt (<b>{len(valid_lines)} cookies</b>)\n"
            f"📦 <b>Dung lượng:</b> <code>{sz / 1024:.1f} KB</code>\n"
            f"🕒 <b>Cập nhật lần cuối:</b> <code>{mtime}</code>\n"
            f"──────────────────────\n"
            f"💡 Gửi file <code>cookies.txt</code> hoặc dùng <code>/set_cookie &lt;nội_dung&gt;</code> để nạp lại cookie mới."
        )
    else:
        return (
            f"🍪 <b>KHO COOKIE (COOKIE VAULT)</b>\n"
            f"──────────────────────\n"
            f"⚪ <b>Trạng thái:</b> Chưa có file cookie\n\n"
            f"💡 <b>Cách nạp cookie:</b>\n"
            f"1. Gửi trực tiếp file <code>cookies.txt</code> (định dạng Netscape) vào nhóm này.\n"
            f"2. Hoặc gửi lệnh <code>/set_cookie &lt;nội dung cookie&gt;</code>."
        )

@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["cookie", "cookies"]) | filters.regex(r"^🍪 Cookies$")))
async def cmd_cookies(client: Client, message: Message):
    text = generate_cookies_text()
    await message.reply_text(text, reply_markup=build_reply_keyboard())


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command("set_cookie"))
async def cmd_set_cookie(client: Client, message: Message):
    raw_text = re.sub(r"^/set_cookie(?:@\w+)?\s*", "", message.text or "", flags=re.IGNORECASE).strip()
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


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^/(?:cancel|stop)_(\d+)(?:@\w+)?$"))
async def cmd_cancel_by_id(client: Client, message: Message):
    match = re.match(r"^/(?:cancel|stop)_(\d+)(?:@\w+)?$", message.text.strip())
    if not match:
        return
    job_id = int(match.group(1))
    await cancel_specific_job(message, job_id)


@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command(["stop", "cancel", "cancel_all", "stop_all"]) | filters.regex(r"^🛑 (?:Hủy tất cả|Hủy tác vụ|Dừng tác vụ)$")))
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



def generate_status_text(chat_id: int) -> str:
    stats = db.get_download_stats(chat_id)
    today_count = stats["today_count"]
    today_size_str = format_bytes(stats["today_bytes"])
    total_count = stats["total_count"]
    total_size_str = format_bytes(stats["total_bytes"])

    total, used, free = shutil.disk_usage(config.DOWNLOAD_DIR)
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
    max_conc = get_max_concurrent_downloads()
    conc_label = "Tuần tự" if max_conc == 1 else "Song song"
    src_title = db.get_crawler_source().upper()
    eng = db.get_uploader_engine()
    eng_label = "Bot MTProto (Nhanh ~8MB/s, max 2GB)" if eng == "bot" else "Userbot (Cá nhân, có FloodWait, max 2-4GB)"

    return (
        "📊 <b>THỐNG KÊ TẢI & TÀI NGUYÊN VPS</b>\n"
        "──────────────────────\n"
        f"📅 <b>Hôm nay:</b> <code>{today_count} video</code> ({today_size_str})\n"
        f"🏆 <b>Tổng cộng đã tải:</b> <code>{total_count} video</code> ({total_size_str})\n"
        "──────────────────────\n"
        f"💻 <b>CPU Usage:</b> {cpu_str}\n"
        f"🧠 <b>RAM:</b> {ram_str}\n"
        f"💾 <b>Ổ cứng trống:</b> <code>{free_gb:.1f} GB</code> / <code>{total_gb:.1f} GB</code> [{disk_safety_badge}]\n"
        f"⚙️ <b>Chế độ tải:</b> <code>{conc_label} ({active_count}/{max_conc} slot)</code>{active_desc}\n"
        f"🚀 <b>Công cụ upload:</b> <code>{eng_label}</code>\n"
        f"🌐 <b>Kho phim active:</b> <code>{src_title}</code>\n"
        f"⏳ <b>Trong hàng đợi:</b> <code>{queued_count} video</code>\n"
        "──────────────────────\n"
        "🟢 <b>MovieBot Dual-Engine vận hành ổn định 24/24</b>"
    )

@bot.on_message(ALLOWED_GROUP_FILTER & (filters.command("status") | filters.regex(r"^📊 Trạng thái$")))
async def cmd_status(client: Client, message: Message):
    status_text = generate_status_text(message.chat.id)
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
    dump_logs_to_file()
    args = message.command if hasattr(message, "command") and message.command else (message.text.strip().split() if message.text else [])
    
    if len(args) >= 2 and args[1].lower() in ["file", "doc", "full", "all"]:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 0:
            await message.reply_document(
                document=LOG_FILE,
                caption=f"📋 <b>File Log Runtime (Tối đa 500 dòng gần nhất)</b>\n🕒 <i>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</i>"
            )
        else:
            await message.reply_text("ℹ️ Chưa có dữ liệu log ghi nhận.")
        return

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

    if len(logs_text) > 3800:
        logs_text = "...\n" + logs_text[-3800:]

    header = f"📋 <b>LOG RUNTIME GẦN NHẤT ({lines_count} dòng)</b>\n"
    footer = f"\n──────────────────────\n💡 Gõ <code>/log file</code> để tải file log đầy đủ 500 dòng."
    await message.reply_text(f"{header}<code>{html.escape(logs_text)}</code>{footer}")


@bot.on_message(filters.command(["restart", "reboot"]) & (ALLOWED_GROUP_FILTER | filters.private))
async def cmd_restart(client: Client, message: Message):
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        return
    await message.reply_text("🔄 <b>Đang khởi động lại MovieBot Service...</b> (Sẽ tự động online lại sau 3 giây)")
    await asyncio.sleep(1)
    os._exit(0)


@user.on_message((filters.me | filters.outgoing) & filters.command(["restart", "reboot"], prefixes=["/", "."]))
async def user_cmd_restart(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return
    await message.reply_text("🔄 <b>Đang khởi động lại MovieBot Service qua Userbot...</b>")
    await asyncio.sleep(1)
    os._exit(0)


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

# ------------------ INLINE MENU CALLBACK HANDLERS ------------------

@bot.on_callback_query(filters.regex(r"^menu_help$"))
async def cb_menu_help(client: Client, query: CallbackQuery):
    await query.answer()
    try:
        await query.message.edit_text(HELP_TEXT, reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_status$"))
async def cb_menu_status(client: Client, query: CallbackQuery):
    await query.answer("📊 Đang cập nhật trạng thái...")
    status_text = generate_status_text(query.message.chat.id)
    try:
        await query.message.edit_text(status_text, reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_dest$"))
async def cb_menu_dest(client: Client, query: CallbackQuery):
    await query.answer()
    dest_text = generate_dest_text()
    try:
        await query.message.edit_text(dest_text, reply_markup=build_dest_inline_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_cookies$"))
async def cb_menu_cookies(client: Client, query: CallbackQuery):
    await query.answer()
    cookies_text = generate_cookies_text()
    try:
        await query.message.edit_text(cookies_text, reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_switch_mode$"))
async def cb_menu_switch_mode(client: Client, query: CallbackQuery):
    cur_mode = db.get_download_mode()
    new_mode = "mp3" if cur_mode == "movie" else "movie"
    db.set_download_mode(new_mode)
    mode_str = "TẢI PHIM (Movie)" if new_mode == "movie" else "TẢI NHẠC (MP3)"
    await query.answer(f"✅ Đã chuyển sang: {mode_str}", show_alert=True)
    try:
        await query.message.edit_reply_markup(reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_switch_uploader$"))
async def cb_menu_switch_uploader(client: Client, query: CallbackQuery):
    new_val = db.toggle_uploader_engine()
    eng_str = "Bot Engine (Nhanh ~8MB/s)" if new_val == "bot" else "Userbot (Tài khoản cá nhân)"
    await query.answer(f"✅ Đã đổi uploader: {eng_str}", show_alert=True)
    try:
        await query.message.edit_reply_markup(reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_clean$"))
async def cb_menu_clean(client: Client, query: CallbackQuery):
    sender_id = query.from_user.id if query.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await query.answer("⛔ Bạn không có quyền dọn dẹp hệ thống.", show_alert=True)
        return

    cleanup_zombie_playwright_browsers()
    cleaned_count = 0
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
                    os.remove(fp)
                    cleaned_count += 1
            except Exception:
                pass

    await query.answer(f"🧹 Đã dọn dẹp {cleaned_count} file tạm & zombie browser!", show_alert=True)
    try:
        await query.message.edit_reply_markup(reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command(["set_commands", "update_commands"]))
async def cmd_update_commands(client: Client, message: Message):
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ Bạn không có quyền thực hiện lệnh này.")
        return

    scope = "default"
    if hasattr(message, "command") and len(message.command) >= 2:
        arg = message.command[1].strip().lower()
        if arg in ("private", "riengtu", "me", "pm", "dm"):
            scope = "private"
        elif arg in ("group", "nhom", "groups"):
            scope = "group"

    status = await message.reply_text(f"⏳ Đang đồng bộ danh sách lệnh lên Telegram (scope: <code>{scope}</code>)...")
    ok = await register_bot_commands(client, scope_type=scope)
    if ok:
        scope_desc = (
            "Chỉ hiển thị trong chat riêng tư (<b>tránh tự động chèn @bot trong nhóm</b>)"
            if scope == "private"
            else "Mọi nơi (Cả nhóm và chat riêng tư)"
        )
        await status.edit_text(
            f"✅ <b>Đã đăng ký Bot Commands thành công!</b>\n"
            f"📌 <b>Phạm vi (Scope):</b> {scope_desc}\n\n"
            f"💡 <i>Gợi ý:</i>\n"
            f"• Dùng <code>/set_commands private</code> nếu chỉ muốn hiện menu lệnh trong tin nhắn riêng để nhóm gõ không bị vướng @.\n"
            f"• Dùng <code>/del_commands</code> nếu muốn xóa sạch danh sách lệnh nhanh khỏi Telegram."
        )
    else:
        await status.edit_text("❌ Đăng ký Bot Commands thất bại. Vui lòng kiểm tra log.")


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command(["del_commands", "delete_commands", "clear_commands"]))
async def cmd_delete_commands(client: Client, message: Message):
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ Bạn không có quyền thực hiện lệnh này.")
        return

    status = await message.reply_text("⏳ Đang xóa danh sách Bot Commands khỏi Telegram...")
    ok = await delete_bot_commands(client, scope_type="all")
    if ok:
        await status.edit_text("✅ <b>Đã xóa toàn bộ Bot Commands khỏi Telegram!</b>\nThanh menu gợi ý khi gõ <code>/</code> đã được dọn sạch.")
    else:
        await status.edit_text("❌ Xóa Bot Commands thất bại. Vui lòng kiểm tra log.")



