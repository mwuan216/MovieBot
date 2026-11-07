import asyncio
import html
import time
from urllib.parse import urlparse
from pyrogram import Client, errors
from pyrogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton
)

import config
import db
from downloader import format_time, format_bytes
from modules.core import logger

def is_authorized_admin(user_id: int) -> bool:
    """Kiểm tra quyền Admin cho các lệnh nhạy cảm (/anti, /clean, /dest...)"""
    if not config.ADMIN_USER_IDS:
        return True
    return bool(user_id and user_id in config.ADMIN_USER_IDS)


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


async def safe_edit_or_reply(msg: Message, text: str, reply_markup=None, client: Client = None, chat_id: int = None, delete_old_on_new: bool = True) -> Message:
    """
    Cập nhật nội dung tin nhắn một cách an toàn và chống kẹt:
    1. Thử edit tin nhắn hiện tại.
    2. Nếu dính FloodWait ngắn (<= 10s): chờ và thử edit lại.
    3. Nếu dính FloodWait dài (> 10s) hoặc edit thất bại:
       Lập tức gửi tin nhắn mới với đầy đủ text và reply_markup để người dùng KHÔNG bị treo giao diện!
       Đồng thời dọn dẹp tin nhắn cũ để tránh trùng lặp.
    """
    if not msg:
        target_chat = chat_id
        if client and target_chat:
            try:
                return await client.send_message(target_chat, text, reply_markup=reply_markup)
            except Exception:
                return None
        return None

    try:
        return await msg.edit_text(text, reply_markup=reply_markup)
    except errors.FloodWait as fw:
        if fw.value <= 10:
            await asyncio.sleep(fw.value + 1)
            try:
                return await msg.edit_text(text, reply_markup=reply_markup)
            except Exception:
                pass
    except errors.MessageNotModified:
        return msg
    except Exception as e:
        logger.warning(f"Lỗi khi edit message #{getattr(msg, 'id', '?')}: {e}")

    # Fallback: Gửi tin nhắn mới ngay lập tức để người dùng không bị kẹt ở trạng thái phân tích
    try:
        new_msg = await msg.reply_text(text, reply_markup=reply_markup)
        if delete_old_on_new:
            asyncio.create_task(auto_delete_message(msg, delay_seconds=2))
        return new_msg
    except errors.FloodWait as fw:
        await asyncio.sleep(fw.value + 1)
        try:
            new_msg = await msg.reply_text(text, reply_markup=reply_markup)
            if delete_old_on_new:
                asyncio.create_task(auto_delete_message(msg, delay_seconds=2))
            return new_msg
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Fallback gửi tin nhắn mới thất bại: {e}")

    return msg


def build_reply_keyboard() -> ReplyKeyboardMarkup:
    """Bàn phím Reply Keyboard bổ trợ ở đáy màn hình - Tương tác giao diện trực quan 1 chạm"""
    mode = db.get_download_mode()
    mode_btn_text = "🎬 Mode: Phim" if mode == "movie" else "🎵 Mode: MP3"
    conc_limit = db.get_concurrency_limit()
    conc_btn_text = "🔄 Tải: Tuần tự" if conc_limit == 1 else "⚡ Tải: Song song"
    eng = db.get_uploader_engine()
    eng_btn_text = "🚀 Up: Bot" if eng == "bot" else "👤 Up: User"
    src = db.get_crawler_source()
    src_labels = {"phimapi": "KKPhim", "vsmov": "VSMov"}
    src_btn_text = f"🌐 Nguồn: {src_labels.get(src, 'KKPhim')}"

    return ReplyKeyboardMarkup([
        [KeyboardButton("🔍 Tìm phim"), KeyboardButton("🔥 Phim mới")],
        [KeyboardButton("🎛 Studio Lọc Phim"), KeyboardButton("🔄 Đồng bộ (Sync)")],
        [KeyboardButton(mode_btn_text), KeyboardButton(conc_btn_text)],
        [KeyboardButton(src_btn_text), KeyboardButton(eng_btn_text)],
        [KeyboardButton("📊 Trạng thái"), KeyboardButton("📋 Hàng đợi")],
        [KeyboardButton("🎯 Nơi lưu"), KeyboardButton("🧹 Dọn rác"), KeyboardButton("📱 Menu Bảng điều khiển")]
    ], resize_keyboard=True)


def build_inline_menu_markup() -> InlineKeyboardMarkup:
    """Bảng Điều Khiển Trung Tâm (Control Hub) - Tương tác giao diện trực quan hoàn toàn qua Button"""
    mode = db.get_download_mode()
    mode_btn_text = "🎬 Định dạng: Phim" if mode == "movie" else "🎵 Định dạng: MP3"
    conc_limit = db.get_concurrency_limit()
    conc_btn_text = "🔄 Tải: Tuần tự (1)" if conc_limit == 1 else "⚡ Tải: Song song (2)"
    src = db.get_crawler_source()
    src_labels = {"phimapi": "KKPhim", "vsmov": "VSMov"}
    src_btn_text = f"🌐 Nguồn: {src_labels.get(src, 'KKPhim')}"
    eng = db.get_uploader_engine()
    eng_btn_text = "🚀 Up: Bot Engine" if eng == "bot" else "👤 Up: Userbot"

    return InlineKeyboardMarkup([
        # Khu vực 1: Khám phá & Lọc phim
        [
            InlineKeyboardButton("🔍 Tìm phim nhanh", callback_data="menu_find_hint"),
            InlineKeyboardButton("🔥 Phim mới hot", callback_data="menu_latest_movies"),
            InlineKeyboardButton("🎛 Studio Lọc Phim", callback_data="menu_filter_studio")
        ],
        # Khu vực 2: Công tắc cấu hình tải & Uploader (1 chạm đổi ngay)
        [
            InlineKeyboardButton(conc_btn_text, callback_data="menu_toggle_conc"),
            InlineKeyboardButton(eng_btn_text, callback_data="menu_switch_uploader")
        ],
        # Khu vực 3: Nguồn phim API & Định dạng
        [
            InlineKeyboardButton(src_btn_text, callback_data="menu_switch_src"),
            InlineKeyboardButton(mode_btn_text, callback_data="menu_switch_mode")
        ],
        # Khu vực 4: Quản lý Đồng bộ (Sync) & Nơi lưu
        [
            InlineKeyboardButton("🔄 Cài đặt Sync Phim", callback_data="open_sync_cap_menu"),
            InlineKeyboardButton("🎯 Đổi Nơi Lưu Trữ", callback_data="menu_dest")
        ],
        # Khu vực 5: Giám sát & Quản lý Hàng đợi
        [
            InlineKeyboardButton("📊 Trạng thái VPS", callback_data="menu_status"),
            InlineKeyboardButton("📋 Quản lý Hàng đợi", callback_data="cmd_queue")
        ],
        # Khu vực 6: Tiện ích & Bảo trì
        [
            InlineKeyboardButton("🛑 Hủy tất cả", callback_data="cancel_all"),
            InlineKeyboardButton("🍪 Cookies", callback_data="menu_cookies"),
            InlineKeyboardButton("🧹 Dọn rác", callback_data="menu_clean")
        ],
        [
            InlineKeyboardButton("❓ Hướng dẫn sử dụng", callback_data="menu_help")
        ]
    ])


async def register_bot_commands(client: Client, scope_type: str = "default") -> bool:
    """Đăng ký danh sách lệnh Bot Command lên Telegram để người dùng gõ / có gợi ý menu nhanh.
    scope_type:
      - 'default': tất cả các chat (nhóm + riêng tư)
      - 'private': chỉ riêng tư (không gắn @bot_username trong nhóm)
      - 'group': chỉ nhóm
    """
    from pyrogram.types import (
        BotCommand,
        BotCommandScopeDefault,
        BotCommandScopeAllPrivateChats,
        BotCommandScopeAllGroupChats
    )
    commands = [
        BotCommand("menu", "🎬 Mở menu điều khiển & trợ giúp"),
        BotCommand("find", "🔍 Tìm & tải phim từ kho phim (KKPhim, VSMov)"),
        BotCommand("phimmoi", "🔥 Xem top phim mới cập nhật hôm nay"),
        BotCommand("browse", "🌐 Khám phá & lọc phim theo Quốc gia, Năm, Danh mục, Thể loại"),
        BotCommand("filter", "🎯 Lọc phim kết hợp: Năm + Quốc gia + Thể loại (vd: /filter 2024 trung-quoc co-trang)"),
        BotCommand("dl", "🔢 Tải tập theo khoảng (vd: /dl lan-huong-nhu-co 17-40)"),
        BotCommand("crawl_pull", "🚀 Kéo phim hàng loạt về Cloud Tele (chống trùng lặp)"),
        BotCommand("pull", "🌐 Kéo phim từ nguồn ngoài / MWPlayer (avdb, xxvn, missav, m3u8)"),
        BotCommand("concurrency", "⚡/🔄 Đổi chế độ: Tải tuần tự (1 job) hoặc Song song (2 job)"),
        BotCommand("source_movie", "🌐 Đổi kho phim (KKPhim, VSMov)"),
        BotCommand("mode", "🔄 Đổi chế độ: Tải Phim hoặc Tải MP3"),
        BotCommand("uploader", "🚀/👤 Đổi engine upload (Bot MTProto vs Userbot)"),
        BotCommand("queue", "📋 Xem tiến trình tải & hàng đợi"),
        BotCommand("cut", "✂️ Cắt đoạn video/audio (vd: /cut 10:00 25:00)"),
        BotCommand("del", "🗑 Xóa tin nhắn (vd: /del vid <10p, /del text all)"),
        BotCommand("status", "📊 Thống kê VPS, ổ cứng & lượt tải"),
        BotCommand("dest", "🎯 Xem & cài đặt nơi lưu media"),
        BotCommand("cookies", "🍪 Quản lý kho Cookie Vault"),
        BotCommand("clean", "🧹 Dọn file tạm & zombie process"),
        BotCommand("cancel_all", "🛑 Hủy toàn bộ hàng đợi tải"),
        BotCommand("sync", "⚡ Copy sạch video từ kênh/nhóm (chính chủ, 0s)"),
        BotCommand("reup", "💾 Tải & Re-Upload video mới độc quyền"),
        BotCommand("sync_caption", "📝 Cài đặt caption khi sync: Giữ bài viết hay Chỉ giữ tag"),
        BotCommand("clean_source", "🧹 Tẩy nhãn forward cho video cũ trong topic"),
        BotCommand("source", "⚙️ Quản lý nguồn Referer chống 403"),
        BotCommand("log", "📜 Xem log hệ thống bot gần nhất"),
        BotCommand("id", "🆔 Lấy Chat ID, Topic ID, User ID"),
        BotCommand("help", "❓ Hướng dẫn sử dụng chi tiết"),
    ]
    try:
        if scope_type == "private":
            await client.set_bot_commands(commands, scope=BotCommandScopeAllPrivateChats())
            try:
                await client.delete_bot_commands(scope=BotCommandScopeAllGroupChats())
            except Exception:
                pass
        elif scope_type == "group":
            await client.set_bot_commands(commands, scope=BotCommandScopeAllGroupChats())
        else:
            await client.set_bot_commands(commands, scope=BotCommandScopeDefault())
        logger.info(f"✅ Đã đăng ký thành công Bot Commands với Telegram (scope={scope_type}).")
        return True
    except Exception as e:
        logger.error(f"❌ Lỗi khi đăng ký Bot Commands với Telegram: {e}")
        return False


async def delete_bot_commands(client: Client, scope_type: str = "all") -> bool:
    """Xóa danh sách Bot Commands khỏi Telegram."""
    from pyrogram.types import (
        BotCommandScopeDefault,
        BotCommandScopeAllPrivateChats,
        BotCommandScopeAllGroupChats
    )
    try:
        if scope_type in ("all", "default"):
            await client.delete_bot_commands(scope=BotCommandScopeDefault())
        if scope_type in ("all", "group"):
            try:
                await client.delete_bot_commands(scope=BotCommandScopeAllGroupChats())
            except Exception:
                pass
        if scope_type in ("all", "private"):
            try:
                await client.delete_bot_commands(scope=BotCommandScopeAllPrivateChats())
            except Exception:
                pass
        logger.info(f"✅ Đã xóa Bot Commands khỏi Telegram (scope={scope_type}).")
        return True
    except Exception as e:
        logger.error(f"❌ Lỗi khi xóa Bot Commands khỏi Telegram: {e}")
        return False


async def build_id_info(client: Client, message: Message) -> str:
    """Tạo báo cáo chi tiết ID cho mọi loại chat/kênh/user/forward/reply"""
    try:
        chat = message.chat
        lines = []

        # 1. Nếu có tham số (vd: /id @username hoặc /id https://t.me/username)
        raw_text = getattr(message, "text", "") or getattr(message, "caption", "") or ""
        cmd_parts = message.command if hasattr(message, "command") and message.command else (raw_text.strip().split() if raw_text else [])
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

        if current_mode == "mp3":
            inline_buttons.append([
                InlineKeyboardButton(f"🎵 Tải MP3 (192k) L[{idx}]", callback_data=f"dl_{idx}_mp3"),
                InlineKeyboardButton(f"✂️ Cắt MP3", callback_data=f"cut_m_{idx}")
            ])
        else:
            if is_stream_audio:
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

