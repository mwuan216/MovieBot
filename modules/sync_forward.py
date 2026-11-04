import os
import re
import html
import time
import shutil
import asyncio
from pyrogram import Client, filters, raw, errors
from pyrogram.enums import ChatType
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery

import config
import db
from downloader import (
    format_time,
    format_bytes,
    parse_time_to_seconds,
    make_progress_bar,
    get_video_metadata,
    generate_thumbnail,
    clean_and_tag_title
)
from modules.core import bot, user, CONTROL_CHATS
from modules.helpers import build_reply_keyboard, auto_delete_message, is_authorized_admin

SYNC_TASK_STATE = {
    "is_running": False,
    "task": None,
    "cancel": False
}

def get_message_duration(msg: Message) -> int:
    """Lấy thời lượng video/audio từ Message (tính bằng giây)"""
    if not msg:
        return 0
    if msg.video and getattr(msg.video, "duration", None):
        return int(msg.video.duration)
    if msg.audio and getattr(msg.audio, "duration", None):
        return int(msg.audio.duration)
    if msg.voice and getattr(msg.voice, "duration", None):
        return int(msg.voice.duration)
    if msg.animation and getattr(msg.animation, "duration", None):
        return int(msg.animation.duration)
    if msg.video_note and getattr(msg.video_note, "duration", None):
        return int(msg.video_note.duration)
    if msg.document:
        for attr in getattr(msg.document, "attributes", []) or []:
            dur = getattr(attr, "duration", None)
            if dur:
                return int(dur)
    return 0


def get_message_file_size(msg: Message) -> int:
    """Lấy dung lượng file của Message (bytes)"""
    if not msg:
        return 0
    if msg.video and getattr(msg.video, "file_size", None):
        return int(msg.video.file_size)
    if msg.document and getattr(msg.document, "file_size", None):
        return int(msg.document.file_size)
    return 0


def get_message_topic_id(msg: Message) -> int | None:
    """Lấy Topic ID (thread ID) của tin nhắn trong Supergroup forum"""
    if not msg:
        return None
    top_id = getattr(msg, "reply_to_top_message_id", None)
    if top_id:
        return top_id
    reply_id = getattr(msg, "reply_to_message_id", None)
    if reply_id:
        return reply_id
    return None


def message_matches_tags(msg: Message, tags: list[str]) -> bool:
    """Kiểm tra tin nhắn có chứa các tag / keyword yêu cầu không"""
    if not tags:
        return True
    
    parts = []
    if msg.caption:
        parts.append(msg.caption)
    if msg.text:
        parts.append(msg.text)
    if msg.document and getattr(msg.document, "file_name", None):
        parts.append(msg.document.file_name)
    if msg.video and getattr(msg.video, "file_name", None):
        parts.append(msg.video.file_name)
        
    full_text = " ".join(parts).lower()
    if not full_text:
        return False
        
    for tag in tags:
        clean_tag = tag.lower().strip()
        if not clean_tag:
            continue
        tag_no_hash = clean_tag.lstrip("#")
        tag_with_hash = f"#{tag_no_hash}"
        
        if clean_tag in full_text or tag_with_hash in full_text or tag_no_hash in full_text:
            return True
            
    return False


def extract_tags_only_caption(raw_text: str) -> str:
    """
    Trích xuất chỉ giữ lại các tag / hashtag từ caption của tin nhắn gốc.
    Xóa sạch 100% nội dung quảng cáo, liên kết, mô tả gốc.
    """
    if not raw_text:
        return ""

    # 1. Tìm tất cả các #hashtag có sẵn trong bài đăng gốc (bao gồm cả Unicode tiếng Việt)
    found_tags = re.findall(r'#[\w\u00C0-\u1EF9]+', raw_text)
    
    unique_tags = []
    seen = set()
    for t in found_tags:
        t_clean = t.strip()
        t_lower = t_clean.lower()
        if t_lower not in seen and len(t_clean) > 1:
            seen.add(t_lower)
            unique_tags.append(t_clean)

    if unique_tags:
        return " ".join(unique_tags)

    # 2. Nếu không có hashtag dạng #tag, kiểm tra mã phim (vd: SSIS-123, FC2-PPV-123)
    code_match = re.search(r'\b([A-Za-z0-9]+-[A-Za-z0-9]+-\d+|[A-Za-z]{2,6}-\d{2,6}|FC2[-_]PPV[-_]\d+)\b', raw_text, re.IGNORECASE)
    if code_match:
        code_tag = f"#{code_match.group(1).upper().replace('-', '_')}"
        return code_tag

    return ""


def _unit_to_seconds(val: float, unit: str) -> int:
    unit = (unit or "m").lower()
    if unit in ["h", "gio", "hour", "hours"]:
        return int(val * 3600)
    elif unit in ["s", "sec", "giay"]:
        return int(val)
    else:  # p, m, min, phut
        return int(val * 60)


def parse_time_filter(arg: str):
    """
    Phân tích chuỗi filter thời lượng:
    >15p, >15m, <60p, >=15p, 15p-60p, dur:>15m, min:15p, max:60p...
    Trả về: (min_sec, max_sec) hoặc None
    """
    arg = arg.strip()
    if arg.lower().startswith(("dur:", "duration:", "time:")):
        arg = arg.split(":", 1)[1].strip()

    m_range = re.match(r"^(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?\s*-\s*(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", arg, re.IGNORECASE)
    if m_range:
        v1, u1, v2, u2 = m_range.groups()
        s1 = _unit_to_seconds(float(v1), u1 or "m")
        s2 = _unit_to_seconds(float(v2), u2 or u1 or "m")
        return min(s1, s2), max(s1, s2)

    if arg.lower().startswith("min:"):
        val_str = arg[4:].strip().lstrip(">= ").lstrip("> ")
        m = re.match(r"^(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", val_str, re.IGNORECASE)
        if m:
            return _unit_to_seconds(float(m.group(1)), m.group(2) or "m"), None
    if arg.lower().startswith("max:"):
        val_str = arg[4:].strip().lstrip("<= ").lstrip("< ")
        m = re.match(r"^(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", val_str, re.IGNORECASE)
        if m:
            return None, _unit_to_seconds(float(m.group(1)), m.group(2) or "m")

    m_op = re.match(r"^(>=|>|<=|<)(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", arg, re.IGNORECASE)
    if m_op:
        op, val, unit = m_op.groups()
        sec = _unit_to_seconds(float(val), unit or "m")
        if op in [">", ">="]:
            return sec, None
        else:
            return None, sec

    return None


def _unit_to_bytes(val: float, unit: str) -> int:
    u = unit.lower()
    if u in ["g", "gb"]:
        return int(val * 1024 * 1024 * 1024)
    elif u in ["m", "mb"]:
        return int(val * 1024 * 1024)
    elif u in ["k", "kb"]:
        return int(val * 1024)
    return int(val)


def parse_size_filter(arg: str):
    """
    Phân tích chuỗi filter dung lượng:
    >100mb, <2gb, size:>500m...
    Trả về: (min_bytes, max_bytes) hoặc None
    """
    arg = arg.strip()
    if arg.lower().startswith("size:"):
        arg = arg[5:].strip()

    m_op = re.match(r"^(>=|>|<=|<)(\d+(?:\.\d+)?)(k|kb|m|mb|g|gb)$", arg, re.IGNORECASE)
    if m_op:
        op, val, unit = m_op.groups()
        b = _unit_to_bytes(float(val), unit)
        if op in [">", ">="]:
            return b, None
        else:
            return None, b
    return None


def parse_tag_filter(arg: str) -> list[str] | None:
    """
    Phân tích chuỗi filter tag:
    #hanhdong, tag:netflix, tags:kinhdi,hanhdong, kw:avatar...
    """
    arg = arg.strip()
    if arg.startswith("#") and len(arg) > 1:
        return [arg]
    if arg.lower().startswith(("tag:", "tags:", "kw:", "find:", "key:")):
        val = arg.split(":", 1)[1].strip()
        tags = [t.strip() for t in val.split(",") if t.strip()]
        return tags if tags else None
    return None


class SyncFilter:
    """Bộ lọc thông minh cho tác vụ đồng bộ/kéo phim từ Channel/Group"""
    def __init__(self):
        self.min_duration: int = 0
        self.max_duration: int = 0
        self.tags: list[str] = []
        self.min_size: int = 0
        self.max_size: int = 0

    def is_empty(self) -> bool:
        return (
            self.min_duration == 0 and
            self.max_duration == 0 and
            not self.tags and
            self.min_size == 0 and
            self.max_size == 0
        )

    def matches(self, msg: Message) -> bool:
        dur = get_message_duration(msg)
        size = get_message_file_size(msg)

        if self.min_duration > 0:
            if dur > 0 and dur < self.min_duration:
                return False
            if dur == 0 and self.min_duration >= 900:
                if size > 0 and size < 40 * 1024 * 1024:
                    return False
        if self.max_duration > 0:
            if dur > 0 and dur > self.max_duration:
                return False

        if self.min_size > 0 and size > 0 and size < self.min_size:
            return False
        if self.max_size > 0 and size > 0 and size > self.max_size:
            return False

        if self.tags:
            if not message_matches_tags(msg, self.tags):
                return False

        return True

    def get_summary(self) -> str:
        items = []
        if self.min_duration > 0:
            min_m = self.min_duration // 60
            items.append(f"⏱ Thời lượng ≥ <b>{min_m}p</b>")
        if self.max_duration > 0:
            max_m = self.max_duration // 60
            items.append(f"⏱ Thời lượng ≤ <b>{max_m}p</b>")
        if self.min_size > 0:
            items.append(f"📦 Dung lượng ≥ <b>{self.min_size // (1024*1024)}MB</b>")
        if self.max_size > 0:
            items.append(f"📦 Dung lượng ≤ <b>{self.max_size // (1024*1024)}MB</b>")
        if self.tags:
            tag_str = ", ".join(f"<code>{t}</code>" for t in self.tags)
            items.append(f"🏷 Tag/Từ khóa: {tag_str}")
        return " | ".join(items) if items else "Không lọc (Lấy tất cả)"


def is_video_message(msg: Message) -> bool:
    """Kiểm tra tin nhắn có phải là video hoặc phim (kể cả file phim định dạng document)"""
    if not msg:
        return False
    if msg.video:
        return True
    if msg.document:
        mime = (msg.document.mime_type or "").lower()
        fname = (msg.document.file_name or "").lower()
        if mime.startswith("video/") or mime in ["application/x-matroska", "application/x-mkv"]:
            return True
        video_exts = (".mp4", ".mkv", ".webm", ".avi", ".mov", ".flv", ".ts", ".wmv", ".m4v", ".3gp")
        if any(fname.endswith(ext) for ext in video_exts):
            return True
    return False


def parse_tg_chat_identifier(raw: str):
    """Phân tích chuỗi đầu vào thành chat ID hoặc username hoặc 'me'"""
    raw = raw.strip()
    if raw.lower() in ["me", "saved", "saved_messages"]:
        return "me"
        
    m_c = re.match(r"^(?:https?://)?(?:t(?:elegram)?\.me)/c/(\d+)(?:/\d+)?/?$", raw, re.IGNORECASE)
    if m_c:
        return int(f"-100{m_c.group(1)}")
        
    m_user = re.match(r"^(?:https?://)?(?:t(?:elegram)?\.me)/([a-zA-Z0-9_]+)(?:/\d+)?/?$", raw, re.IGNORECASE)
    if m_user:
        uname = m_user.group(1)
        if uname.lower() not in ["joinchat", "c"]:
            return f"@{uname}"
            
    if raw.startswith("-100") and raw[4:].isdigit():
        return int(raw)
    if raw.startswith("-") and raw[1:].isdigit():
        return int(raw)
    if raw.isdigit():
        return int(raw)
        
    if raw.startswith("@"):
        return raw
        
    if re.match(r"^[a-zA-Z0-9_]{4,}$", raw):
        return f"@{raw}"
        
    return raw


def extract_sync_params(message: Message):
    """
    Phân tích tham số cho lệnh /sync_vid /reup /sync_channel kèm Bộ lọc (Filter) & Chế độ (copy / reup):
    Trả về: (source_target, limit, sync_filter, is_cancel, show_help, sync_mode)
    """
    text = (message.text or "").strip()
    parts = text.split()
    
    if len(parts) >= 2 and parts[1].lower() in ["cancel", "stop", "huy", "dung"]:
        return None, None, None, True, False, "copy"

    source_target = None
    limit = None
    sync_filter = SyncFilter()
    sync_mode = "copy"

    # Nhận diện chế độ qua tên lệnh gọi
    cmd_token = parts[0].lstrip("/.!").split("@")[0].lower() if parts else ""
    if cmd_token in ["reup", "sync_reup"]:
        sync_mode = "reup"

    reply_msg = message.reply_to_message
    if reply_msg:
        if reply_msg.forward_from_chat:
            source_target = reply_msg.forward_from_chat.id
        elif reply_msg.forward_from:
            source_target = reply_msg.forward_from.id

    tokens = parts[1:]
    for token in tokens:
        token_str = token.strip()
        if not token_str:
            continue

        if token_str.lower() in ["reup", "mode:reup", "upload"]:
            sync_mode = "reup"
            continue
        elif token_str.lower() in ["copy", "mode:copy", "forward"]:
            sync_mode = "copy"
            continue

        if token_str.lower().startswith("limit:"):
            v = token_str[6:].strip()
            if v.isdigit():
                limit = int(v)
                continue
        elif token_str.isdigit() and int(token_str) < 100000:
            if limit is None:
                limit = int(token_str)
                continue

        t_res = parse_time_filter(token_str)
        if t_res:
            min_s, max_s = t_res
            if min_s is not None:
                sync_filter.min_duration = min_s
            if max_s is not None:
                sync_filter.max_duration = max_s
            continue

        s_res = parse_size_filter(token_str)
        if s_res:
            min_b, max_b = s_res
            if min_b is not None:
                sync_filter.min_size = min_b
            if max_b is not None:
                sync_filter.max_size = max_b
            continue

        tag_res = parse_tag_filter(token_str)
        if tag_res:
            sync_filter.tags.extend(tag_res)
            continue

        if not source_target:
            if (
                token_str.startswith(("@", "-100", "-")) or
                "t.me/" in token_str or
                "telegram.me/" in token_str or
                token_str.lower() in ["me", "saved", "saved_messages"]
            ):
                source_target = parse_tg_chat_identifier(token_str)
                continue

    if not source_target:
        if message.chat.type in [ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL]:
            source_target = message.chat.id
        else:
            return None, None, None, False, True, sync_mode

    return source_target, limit, sync_filter, False, False, sync_mode


SYNC_VID_HELP_TEXT = (
    "📖 <b>HƯỚNG DẪN ĐỒNG BỘ & SỞ HỮU PHIM VỀ TOPIC MOVIE:</b>\n"
    "──────────────────────\n"
    "Hỗ trợ sao chép sạch chính chủ (bỏ nhãn Forward) hoặc Re-Upload độc quyền từ Kênh/Group về Topic Movie!\n\n"
    "⚡ <b>Chế độ 1: COPY SIÊU TỐC (Mặc định - Khuyên dùng)</b>\n"
    "• Xóa sạch nhãn 'Đã chuyển tiếp từ', hiển thị 100% do bạn gửi.\n"
    "• Cực nhanh: 1.000 video chỉ mất ~2 phút, 0 MB ổ cứng VPS!\n"
    "• Cú pháp: <code>/sync_vid @ten_kenh &gt;15p</code>\n\n"
    "💾 <b>Chế độ 2: RE-UPLOAD ĐỘC QUYỀN (Tải về VPS ➔ Upload mới)</b>\n"
    "• Tải file về và đăng lại mới hoàn toàn, vượt qua các kênh Chống Copy.\n"
    "• Cú pháp: <code>/reup @ten_kenh 10</code> hoặc <code>/sync_vid @ten_kenh reup &gt;30p 10</code>\n\n"
    "👉 <b>Cách dùng nhanh:</b>\n"
    "1. <b>Reply (Trả lời)</b> 1 tin nhắn đã forward từ kênh đích:\n"
    "   • <code>/sync_vid &gt;15p</code> <i>(Copy sạch phim dài trên 15 phút)</i>\n"
    "   • <code>/sync_vid #hanhdong 20</code> <i>(Lấy 20 phim tag #hanhdong)</i>\n"
    "   • <code>/reup 10</code> <i>(Tải và reup mới hoàn toàn 10 phim)</i>\n"
    "2. <b>Gõ trực tiếp Link hoặc Username kèm Bộ lọc:</b>\n"
    "   • <code>/sync_vid @ten_kenh &gt;15p #vietsub 30</code>\n"
    "   • <code>/reup @ten_kenh &gt;20m 10</code>\n"
    "   • <code>/sync_vid https://t.me/c/1234567890/100</code>\n\n"
    "🎯 <b>Các loại bộ lọc:</b>\n"
    "• ⏱ <b>Thời lượng:</b> <code>&gt;15p</code>, <code>&gt;1h</code>, <code>&lt;60p</code>, <code>15p-45p</code>\n"
    "• 🏷 <b>Tag/Keyword:</b> <code>#hanhdong</code>, <code>tag:netflix</code>, <code>kw:marvel</code>\n"
    "• 📦 <b>Dung lượng:</b> <code>&gt;100mb</code>, <code>&lt;2gb</code>, <code>size:&gt;500m</code>\n"
    "• 🔢 <b>Giới hạn số lượng:</b> <code>30</code> hoặc <code>limit:30</code>\n"
    "🛑 <i>Dừng tiến trình bất kỳ lúc nào: <code>/sync_vid cancel</code></i>\n"
)


async def execute_sync_video_process(responder_client: Client, message: Message, fallback_chat_id: int | str = None):
    """Xử lý đồng bộ / forward video từ bất kỳ cuộc trò chuyện nguồn nào về Topic Movie"""
    global SYNC_TASK_STATE

    source_target, limit, sync_filter, is_cancel, show_help, sync_mode = extract_sync_params(message)
    if not source_target and fallback_chat_id and not show_help:
        source_target = fallback_chat_id

    if is_cancel:
        if SYNC_TASK_STATE["is_running"]:
            SYNC_TASK_STATE["cancel"] = True
            await message.reply_text("🛑 Đã gửi tín hiệu dừng đồng bộ video!")
        else:
            await message.reply_text("ℹ️ Hiện không có tiến trình đồng bộ nào đang chạy.")
        return

    if show_help or not source_target:
        await message.reply_text(SYNC_VID_HELP_TEXT, reply_markup=build_reply_keyboard())
        return

    if SYNC_TASK_STATE["is_running"]:
        await message.reply_text("⚠️ Đang có một tiến trình đồng bộ đang chạy dở! Gõ <code>/sync_vid cancel</code> để dừng.")
        return

    topics = db.get_topic_destinations()
    group_id_str = topics.get("movie_group_id") or topics.get("group_id") or "-1004495574377"
    topic_movie_str = topics.get("topic_movie") or "317"

    try:
        target_group_id = int(group_id_str)
        target_topic_id = int(topic_movie_str)
    except ValueError:
        target_group_id = -1004495574377
        target_topic_id = 317

    check_msg = await message.reply_text("⏳ Đang kết nối và kiểm tra kênh nguồn...")
    try:
        src_chat = await user.get_chat(source_target)
        actual_source_id = src_chat.id
        source_title = src_chat.title or src_chat.first_name or str(src_chat.id)
        source_username = f"@{src_chat.username}" if getattr(src_chat, "username", None) else ""
        has_protected = getattr(src_chat, "has_protected_content", False)
    except errors.ChannelPrivate:
        await check_msg.edit_text(
            f"❌ <b>Không thể truy cập Kênh/Nhóm:</b> <code>{source_target}</code>\n"
            f"⚠️ <b>Lý do:</b> Đây là kênh/nhóm riêng tư mà tài khoản Userbot chưa tham gia!\n\n"
            f"💡 <i>Vui lòng dùng tài khoản Userbot tham gia (Join) kênh/nhóm này trước rồi thử lại.</i>"
        )
        return
    except Exception as e:
        await check_msg.edit_text(
            f"❌ <b>Lỗi khi tìm kênh/nhóm nguồn:</b> <code>{source_target}</code>\n"
            f"⚠️ Chi tiết: <code>{html.escape(str(e))}</code>\n\n"
            f"💡 <i>Hãy kiểm tra lại Link, Username hoặc ID kênh.</i>"
        )
        return

    # Nếu kênh có protected_content mà người dùng dùng chế độ copy -> cảnh báo
    if has_protected and sync_mode == "copy":
        mode_notice = "\n⚠️ <i>Kênh này bật Chống sao chép. Nếu Telegram chặn, hãy dùng lệnh <code>/reup</code>!</i>"
    else:
        mode_notice = ""

    limit_desc = f" (Tối đa: <b>{limit} phim</b>)" if limit else " (Toàn bộ kho phim)"
    filter_summary = sync_filter.get_summary() if sync_filter else "Không lọc"
    filter_block = f"\n🔍 <b>Bộ lọc:</b> {filter_summary}" if not sync_filter.is_empty() else ""
    mode_label = "⚡ <b>Copy Siêu Tốc</b> (Chính chủ, không nhãn Forward)" if sync_mode == "copy" else "💾 <b>Re-Upload Độc Quyền</b> (Tải về VPS ➔ Upload mới 100%)"

    status_msg = await check_msg.edit_text(
        f"🔄 <b>BẮT ĐẦU ĐỒNG BỘ VIDEO ➔ TOPIC MOVIE</b>\n"
        f"──────────────────────\n"
        f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b> {source_username} (<code>{actual_source_id}</code>)\n"
        f"⚙️ <b>Cơ chế:</b> {mode_label}\n"
        f"🎯 <b>Chế độ:</b> Quét video/phim{limit_desc}{filter_block}\n"
        f"👥 <b>Nhóm đích:</b> <code>{target_group_id}</code>\n"
        f"🎬 <b>Topic Movie:</b> <code>{target_topic_id}</code>{mode_notice}\n"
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
            video_msg_ids = []
            video_captions = {}
            async for msg in user.get_chat_history(actual_source_id):
                if SYNC_TASK_STATE["cancel"]:
                    break
                scanned_count += 1
                if is_video_message(msg):
                    if sync_filter.matches(msg):
                        video_msg_ids.append(msg.id)
                        raw_c = msg.caption or msg.text or ""
                        video_captions[msg.id] = extract_tags_only_caption(raw_c)
                        if limit and len(video_msg_ids) >= limit:
                            break

                if time.time() - last_update > 3.0:
                    last_update = time.time()
                    limit_str = f"/{limit}" if limit else ""
                    filter_hint = f"\n• 🎯 Bộ lọc: {filter_summary}" if not sync_filter.is_empty() else ""
                    try:
                        await status_msg.edit_text(
                            f"🔍 <b>Đang quét & lọc video từ:</b> <b>{html.escape(source_title)}</b>\n"
                            f"• Đã duyệt: <b>{scanned_count}</b> tin nhắn\n"
                            f"• Khớp bộ lọc: <b>{len(video_msg_ids)}{limit_str}</b> video/phim{filter_hint}",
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
                empty_reason = f" phù hợp với bộ lọc ({filter_summary})" if not sync_filter.is_empty() else ""
                await status_msg.edit_text(f"ℹ️ Không tìm thấy video/phim nào{empty_reason} trong <b>{html.escape(source_title)}</b> (Đã duyệt {scanned_count} tin nhắn)!")
                return

            video_msg_ids.reverse()
            total_videos = len(video_msg_ids)

            await status_msg.edit_text(
                f"🚀 <b>Bắt đầu chuyển {total_videos} video sang Topic Movie...</b>\n"
                f"⏳ Chờ Userbot xử lý theo cơ chế {mode_label}...",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                ]])
            )

            try:
                chat_obj = await user.get_chat(target_group_id)
                to_peer = await user.resolve_peer(chat_obj.id)
            except Exception:
                to_peer = await user.resolve_peer(target_group_id)

            from_peer = await user.resolve_peer(actual_source_id)

            if sync_mode == "copy":
                is_restricted_err = False
                for idx, vid_id in enumerate(video_msg_ids, start=1):
                    if SYNC_TASK_STATE["cancel"]:
                        break

                    clean_tags = video_captions.get(vid_id, "")
                    copied_ok = False

                    # Cách 1: Ưu tiên copy_message để vừa xóa nhãn forward vừa chỉ giữ lại tag
                    try:
                        await user.copy_message(
                            chat_id=target_group_id,
                            from_chat_id=actual_source_id,
                            message_id=vid_id,
                            caption=clean_tags,
                            reply_to_message_id=target_topic_id
                        )
                        forwarded_count += 1
                        copied_ok = True
                    except errors.FloodWait as fw:
                        await asyncio.sleep(fw.value + 1)
                        try:
                            await user.copy_message(
                                chat_id=target_group_id,
                                from_chat_id=actual_source_id,
                                message_id=vid_id,
                                caption=clean_tags,
                                reply_to_message_id=target_topic_id
                            )
                            forwarded_count += 1
                            copied_ok = True
                        except Exception as e_retry:
                            print(f"[Copy retry error {vid_id}] {e_retry}", flush=True)
                    except errors.ChatForwardsRestricted:
                        is_restricted_err = True
                        break
                    except Exception as copy_err:
                        # Fallback nếu copy_message qua file_id lỗi: Dùng ForwardMessages + edit_message_caption
                        try:
                            drop_cap = (clean_tags == "")
                            r = await user.invoke(
                                raw.functions.messages.ForwardMessages(
                                    to_peer=to_peer,
                                    from_peer=from_peer,
                                    id=[vid_id],
                                    random_id=[user.rnd_id()],
                                    top_msg_id=target_topic_id,
                                    drop_author=True,
                                    drop_media_captions=drop_cap
                                )
                            )
                            forwarded_count += 1
                            copied_ok = True
                            if clean_tags and hasattr(r, "updates"):
                                for u in r.updates:
                                    msg_obj = getattr(u, "message", None)
                                    if msg_obj and getattr(msg_obj, "id", None):
                                        try:
                                            await user.edit_message_caption(
                                                chat_id=target_group_id,
                                                message_id=msg_obj.id,
                                                caption=clean_tags
                                            )
                                        except Exception:
                                            pass
                                        break
                        except errors.ChatForwardsRestricted:
                            is_restricted_err = True
                            break
                        except Exception as fwd_err:
                            error_count += 1
                            print(f"[Sync Copy/Forward Error {vid_id}] {fwd_err}", flush=True)

                    if not copied_ok and not is_restricted_err:
                        error_count += 1

                    now = time.time()
                    if now - last_update > 3.0 or (forwarded_count + error_count) == total_videos:
                        last_update = now
                        pct = int((forwarded_count + error_count) / total_videos * 100)
                        try:
                            await status_msg.edit_text(
                                f"⚡ <b>Đang Copy Siêu Tốc sang Topic Movie:</b>\n"
                                f"──────────────────────\n"
                                f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                                f"🎬 <b>Tiến độ:</b> <code>{forwarded_count}/{total_videos}</code> (<b>{pct}%</b>)\n"
                                f"🏷 <b>Caption:</b> <i>Đã xóa sạch bài gốc, chỉ giữ lại tag</i>\n"
                                f"⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                                f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                                reply_markup=InlineKeyboardMarkup([[
                                    InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                ]])
                            )
                        except Exception:
                            pass

                    await asyncio.sleep(0.3)

                if is_restricted_err:
                    await status_msg.edit_text(
                        f"❌ <b>BỊ CHẶN BỞI TELEGRAM (RESTRICTED CONTENT)</b>\n"
                        f"──────────────────────\n"
                        f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                        f"⚠️ Kênh này bật bảo vệ chống sao chép (Chống copy & forward tin nhắn).\n"
                        f"🎬 Đã chuyển được: <code>{forwarded_count}/{total_videos}</code> video trước khi bị chặn.\n\n"
                        f"💡 <b>Giải pháp:</b> Hãy dùng lệnh <b>Re-Upload Độc Quyền</b> để Userbot tự động tải về và upload file mới hoàn toàn:\n"
                        f"👉 Cú pháp: <code>/reup {source_target} 10</code>"
                    )
                    return
            else:
                # sync_mode == "reup" (Tải về VPS -> Upload mới hoàn toàn)
                os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
                for idx, vid_id in enumerate(video_msg_ids, start=1):
                    if SYNC_TASK_STATE["cancel"]:
                        break

                    temp_file = None
                    thumb_file = None
                    try:
                        src_msg = await user.get_messages(actual_source_id, vid_id)
                        if not src_msg or not is_video_message(src_msg):
                            continue

                        caption = extract_tags_only_caption(src_msg.caption or src_msg.text or "")
                        file_size = get_message_file_size(src_msg)
                        duration_hint = get_message_duration(src_msg)
                        size_str = f" ({format_bytes(file_size)})" if file_size > 0 else ""

                        now = time.time()
                        try:
                            await status_msg.edit_text(
                                f"💾 <b>Đang Re-Upload video [{idx}/{total_videos}]:</b>\n"
                                f"──────────────────────\n"
                                f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                                f"📥 <i>Đang tải file từ Telegram về VPS{size_str}...</i>\n"
                                f"🎬 <b>Thành công:</b> <code>{forwarded_count}/{total_videos}</code> | ⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                                f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                                reply_markup=InlineKeyboardMarkup([[
                                    InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                ]])
                            )
                        except Exception:
                            pass

                        safe_prefix = f"reup_{vid_id}_{int(time.time())}"
                        target_temp = os.path.join(config.DOWNLOAD_DIR, f"{safe_prefix}.mp4")
                        temp_file = await user.download_media(src_msg, file_name=target_temp)
                        if not temp_file or not os.path.exists(temp_file):
                            error_count += 1
                            continue

                        if SYNC_TASK_STATE["cancel"]:
                            break

                        vid_dur, width, height = get_video_metadata(temp_file)
                        if not vid_dur or vid_dur <= 0:
                            vid_dur = duration_hint

                        thumb_candidate = os.path.join(config.DOWNLOAD_DIR, f"{safe_prefix}_thumb.jpg")
                        thumb_file = generate_thumbnail(temp_file, thumb_candidate, vid_dur)

                        try:
                            await status_msg.edit_text(
                                f"💾 <b>Đang Re-Upload video [{idx}/{total_videos}]:</b>\n"
                                f"──────────────────────\n"
                                f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                                f"📤 <i>Đang tải lên Topic Movie{size_str}...</i>\n"
                                f"🎬 <b>Thành công:</b> <code>{forwarded_count}/{total_videos}</code> | ⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                                f"⏱ <b>Thời gian:</b> <code>{int(time.time() - start_time)}s</code>",
                                reply_markup=InlineKeyboardMarkup([[
                                    InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                ]])
                            )
                        except Exception:
                            pass

                        upload_kwargs = {
                            "chat_id": target_group_id,
                            "video": temp_file,
                            "caption": caption[:1024] if caption else None,
                            "duration": int(vid_dur) if vid_dur else None,
                            "width": width if width else None,
                            "height": height if height else None,
                            "thumb": thumb_file if (thumb_file and os.path.exists(thumb_file)) else None,
                            "supports_streaming": True,
                            "reply_to_message_id": target_topic_id
                        }
                        try:
                            await user.send_video(**upload_kwargs)
                            forwarded_count += 1
                        except Exception as upload_err:
                            if "reply_to_message_id" in upload_kwargs:
                                upload_kwargs.pop("reply_to_message_id", None)
                                await user.send_video(**upload_kwargs)
                                forwarded_count += 1
                            else:
                                raise upload_err

                    except Exception as ex:
                        error_count += 1
                        print(f"[Reup Error msg {vid_id}] {ex}", flush=True)
                    finally:
                        if temp_file and os.path.exists(temp_file):
                            try:
                                os.remove(temp_file)
                            except Exception:
                                pass
                        if thumb_file and os.path.exists(thumb_file):
                            try:
                                os.remove(thumb_file)
                            except Exception:
                                pass

                    await asyncio.sleep(2.0)

            elapsed = int(time.time() - start_time)
            cancel_note = " <i>(Đã dừng sớm theo yêu cầu)</i>" if SYNC_TASK_STATE["cancel"] else ""
            mode_lbl = "Copy Siêu Tốc (Chính chủ)" if sync_mode == "copy" else "Re-Upload Độc Quyền"
            filter_note = f"\n🔍 <b>Bộ lọc:</b> {filter_summary}" if not sync_filter.is_empty() else ""
            await status_msg.edit_text(
                f"✅ <b>HOÀN TẤT ĐỒNG BỘ VIDEO!</b>{cancel_note}\n"
                f"──────────────────────\n"
                f"📍 <b>Nguồn quét:</b> <b>{html.escape(source_title)}</b>\n"
                f"⚡ <b>Cơ chế:</b> <b>{mode_lbl}</b>\n"
                f"🎬 <b>Tổng video thành công:</b> <code>{forwarded_count}/{total_videos}</code>{filter_note}\n"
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


SYNC_COMMAND_NAMES = [
    "sync_vid", "sync_video", "sync_channel", "forward_channel", 
    "clone_channel", "sync_saved", "forward_saved", "sync_movie",
    "sync_reup", "reup"
]


@bot.on_message(filters.command(SYNC_COMMAND_NAMES))
async def bot_cmd_sync_vid(client: Client, message: Message):
    await execute_sync_video_process(client, message, fallback_chat_id=message.chat.id)


@user.on_message((filters.me | filters.outgoing) & filters.command(SYNC_COMMAND_NAMES, prefixes=["/", "."]))
async def user_cmd_sync_vid(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return
    await execute_sync_video_process(client, message, fallback_chat_id=message.chat.id)


@bot.on_callback_query(filters.regex(r"^cancel_sync_saved$"))
async def cb_cancel_sync_saved(client: Client, callback_query: CallbackQuery):
    global SYNC_TASK_STATE
    if SYNC_TASK_STATE["is_running"]:
        SYNC_TASK_STATE["cancel"] = True
        await callback_query.answer("Đang dừng đồng bộ...", show_alert=True)
    else:
        await callback_query.answer("Không có tiến trình nào đang chạy.", show_alert=False)


def parse_del_args(text: str) -> tuple:
    """
    Phân tích linh hoạt cú pháp lệnh /del để trích xuất bộ lọc:
    - /del vid <10p          -> video có thời lượng < 10 phút, tất cả
    - /del vid <10p 20       -> video < 10 phút, tối đa 20 tin
    - /del text all          -> tất cả tin nhắn thuần text
    - /del text 50           -> tối đa 50 tin nhắn text
    - /del vid all           -> tất cả video
    - /del photo 10          -> 10 ảnh
    - /del audio <5p         -> audio < 5 phút
    - /del bot all           -> tất cả tin nhắn từ bot
    - /del all               -> tất cả tin nhắn trong phạm vi quét
    - /del 20                -> 20 tin nhắn gần nhất bất kỳ
    - /del                   -> 1 tin nhắn gần nhất
    Trả về: (msg_type, dur_op, dur_sec, dur_raw, count)
    """
    raw_cmd = re.sub(r"^[/.!](?:del|delete|purge)(?:@\w+)?\s*", "", text or "", flags=re.IGNORECASE).strip()
    dur_op, dur_sec, dur_raw = None, None, None
    m_dur = re.search(r"([<>]=?|==|=)\s*([0-9a-zA-Z.:]+)", raw_cmd)
    if m_dur:
        dur_op = m_dur.group(1)
        dur_raw = m_dur.group(2)
        dur_sec = parse_time_to_seconds(dur_raw)
        raw_cmd = raw_cmd[:m_dur.start()] + " " + raw_cmd[m_dur.end():]

    tokens = raw_cmd.strip().lower().split()
    msg_type = None
    count = None

    for t in tokens:
        if t in ("vid", "video", "phim", "clip"):
            msg_type = "video"
        elif t in ("text", "txt", "tinnhan", "chu"):
            msg_type = "text"
        elif t in ("photo", "pic", "anh", "image"):
            msg_type = "photo"
        elif t in ("audio", "mp3", "nhac", "music", "voice"):
            msg_type = "audio"
        elif t == "media":
            msg_type = "media"
        elif t in ("fwd", "forward", "nguon", "chuyentiep"):
            msg_type = "fwd"
        elif t in ("bot", "bots"):
            msg_type = "bot"
        elif t in ("all", "tatca", "full"):
            count = "all"
        elif t.isdigit():
            count = int(t)

    if count is None:
        if dur_sec is not None or msg_type is not None:
            count = "all"
        else:
            count = 1

    return msg_type, dur_op, dur_sec, dur_raw, count


def check_message_matches(msg: Message, msg_type: str, dur_op: str, dur_sec: float, topic_id: int = None) -> bool:
    """Kiểm tra một tin nhắn có thỏa mãn các tiêu chí lọc (topic, type, duration) không"""
    if not msg:
        return False

    # 1. Topic check: Nếu lệnh chạy trong 1 topic thì chỉ match tin nhắn của topic đó
    if topic_id is not None:
        msg_topic = get_message_topic_id(msg)
        if msg_topic != topic_id:
            return False

    # 2. Phân loại tin nhắn
    is_video = bool(msg.video or msg.animation or msg.video_note or (msg.document and (
        (getattr(msg.document, "mime_type", "") or "").startswith("video/") or
        (getattr(msg.document, "file_name", "") or "").lower().endswith((".mp4", ".mkv", ".mov", ".avi", ".webm", ".ts", ".flv"))
    )))
    is_photo = bool(msg.photo)
    is_audio = bool(msg.audio or msg.voice or (msg.document and (
        (getattr(msg.document, "mime_type", "") or "").startswith("audio/") or
        (getattr(msg.document, "file_name", "") or "").lower().endswith((".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus"))
    )))
    is_media = bool(is_video or is_photo or is_audio or msg.document or msg.sticker)
    is_text = bool((msg.text or (msg.caption and not is_media)) and not is_media)
    is_bot = bool(msg.from_user and msg.from_user.is_bot)
    is_fwd = bool(msg.forward_date or msg.forward_from or msg.forward_from_chat)

    if msg_type == "video" and not is_video:
        return False
    elif msg_type == "fwd" and not (is_video and is_fwd):
        return False
    elif msg_type == "text" and not is_text:
        return False
    elif msg_type == "photo" and not is_photo:
        return False
    elif msg_type == "audio" and not is_audio:
        return False
    elif msg_type == "media" and not is_media:
        return False
    elif msg_type == "bot" and not is_bot:
        return False

    # 3. Kiểm tra điều kiện thời lượng (nếu có)
    if dur_sec is not None and dur_op is not None:
        dur = get_message_duration(msg)
        if dur <= 0:
            return False

        if dur_op == "<":
            if not (dur < dur_sec):
                return False
        elif dur_op in ("<=", "=<"):
            if not (dur <= dur_sec):
                return False
        elif dur_op == ">":
            if not (dur > dur_sec):
                return False
        elif dur_op in (">=", "=>"):
            if not (dur >= dur_sec):
                return False
        elif dur_op in ("==", "="):
            if abs(dur - dur_sec) > 2.0:
                return False

    return True


async def execute_delete_messages(client: Client, message: Message):
    """
    Xóa tin nhắn linh hoạt tại chat/kênh hiện tại với hỗ trợ bộ lọc đa năng:
    - Loại: vid/text/photo/audio/media/bot
    - Thời lượng: <10p, >30m, <=15p...
    - Số lượng: [N] hoặc all (quét tối đa 500 tin)
    """
    text = (message.text or "").strip()
    msg_type, dur_op, dur_sec, dur_raw, count = parse_del_args(text)

    if isinstance(count, int) and count <= 0:
        await message.reply_text("⚠️ Số lượng tin nhắn cần xóa phải lớn hơn 0.")
        return

    chat_id = message.chat.id
    topic_id = get_message_topic_id(message)

    # Xây dựng mô tả bộ lọc để hiển thị cho người dùng
    filter_descs = []
    type_names = {
        "video": "🎬 Video",
        "text": "💬 Text",
        "photo": "🖼 Photo",
        "audio": "🎵 Audio/MP3",
        "media": "📦 Media",
        "bot": "🤖 Bot",
        "fwd": "🔄 Video Dính Nguồn (Forward)",
    }
    if msg_type:
        filter_descs.append(f"Loại: <b>{type_names.get(msg_type, msg_type)}</b>")
    if dur_op and dur_raw:
        filter_descs.append(f"Thời lượng: <code>{dur_op} {dur_raw}</code>")
    if topic_id:
        filter_descs.append(f"Topic: <code>#{topic_id}</code>")
    count_label = "Tất cả (tối đa 500)" if count == "all" else f"Tối đa {count} tin"
    filter_descs.append(f"Số lượng: <code>{count_label}</code>")
    filter_info = " | ".join(filter_descs)

    status_msg = await message.reply_text(f"⏳ Đang quét và lọc tin nhắn ({filter_info})...")

    # Giới hạn quét lịch sử
    scan_limit = 500 if count == "all" else min(1000, max(int(count) * 6, 200))
    trigger_msg_id = message.id
    matching_msg_ids = []

    # Quét lịch sử: ưu tiên user client, fallback client (bot)
    try:
        async for m in user.get_chat_history(chat_id, limit=scan_limit):
            if status_msg and m.id == status_msg.id:
                continue
            if m.id == trigger_msg_id:
                continue
            if check_message_matches(m, msg_type, dur_op, dur_sec, topic_id=topic_id):
                matching_msg_ids.append(m.id)
                if isinstance(count, int) and len(matching_msg_ids) >= count:
                    break
    except Exception:
        matching_msg_ids.clear()
        try:
            async for m in client.get_chat_history(chat_id, limit=scan_limit):
                if status_msg and m.id == status_msg.id:
                    continue
                if m.id == trigger_msg_id:
                    continue
                if check_message_matches(m, msg_type, dur_op, dur_sec, topic_id=topic_id):
                    matching_msg_ids.append(m.id)
                    if isinstance(count, int) and len(matching_msg_ids) >= count:
                        break
        except Exception as e:
            await status_msg.edit_text(f"❌ Không thể đọc lịch sử tin nhắn: {e}")
            return

    # Nếu người dùng reply trực tiếp vào 1 tin nhắn và dùng /del (không có bộ lọc phức tạp)
    if not msg_type and not dur_sec and count == 1 and message.reply_to_message:
        replied_id = message.reply_to_message.id
        if replied_id != status_msg.id and replied_id not in matching_msg_ids:
            matching_msg_ids.insert(0, replied_id)

    if not matching_msg_ids:
        final_msg = await status_msg.edit_text(f"ℹ️ Không tìm thấy tin nhắn nào thỏa mãn bộ lọc:\n{filter_info}")
        try:
            await message.delete()
        except Exception:
            pass
        asyncio.create_task(auto_delete_message(final_msg, delay_seconds=6))
        return

    # Chuẩn bị danh sách xóa: bao gồm cả tin nhắn lệnh gọi /del
    all_to_delete = list(matching_msg_ids)
    if trigger_msg_id not in all_to_delete and trigger_msg_id != status_msg.id:
        all_to_delete.append(trigger_msg_id)

    deleted_total = 0
    chunk_size = 100
    for i in range(0, len(all_to_delete), chunk_size):
        chunk = all_to_delete[i:i + chunk_size]
        success = False
        try:
            await user.delete_messages(chat_id=chat_id, message_ids=chunk)
            deleted_total += len([mid for mid in chunk if mid in matching_msg_ids])
            success = True
        except Exception:
            pass

        if not success:
            try:
                await client.delete_messages(chat_id=chat_id, message_ids=chunk)
                deleted_total += len([mid for mid in chunk if mid in matching_msg_ids])
            except Exception as e:
                print(f"[Del Error] {e}", flush=True)

        await asyncio.sleep(0.3)

    final_msg = await status_msg.edit_text(
        f"🗑 <b>Đã xóa thành công {deleted_total} tin nhắn!</b>\n"
        f"🔍 <b>Bộ lọc:</b> {filter_info}"
    )
    asyncio.create_task(auto_delete_message(final_msg, delay_seconds=5))


@bot.on_message(filters.command(["del", "delete", "purge"]))
async def bot_cmd_del(client: Client, message: Message):
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ Bạn không có quyền sử dụng lệnh này.")
        return
    await execute_delete_messages(client, message)


@user.on_message((filters.me | filters.outgoing) & filters.command(["del", "delete", "purge"], prefixes=["/", "."]))
async def user_cmd_del(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith(("/", ".")):
        return
    await execute_delete_messages(client, message)


CLEAN_SOURCE_HELP_TEXT = (
    "📖 <b>HƯỚNG DẪN TẨY NGUỒN (XÓA NHÃN FORWARD & CHỈ GIỮ TAG):</b>\n"
    "──────────────────────\n"
    "Tính năng quét các video trong <b>Topic Movie đích</b> đang dính nhãn <i>'Đã chuyển tiếp từ...'</i> để chuyển đổi thành tin nhắn chính chủ (bỏ nhãn nguồn, xóa sạch bài viết rác, chỉ giữ lại tag) và xóa tin cũ đi!\n\n"
    "👉 <b>Cách sử dụng:</b>\n"
    "• <code>/clean_source</code> : Tẩy nguồn cho 20 video dính forward trong Topic Movie\n"
    "• <code>/clean_source 50</code> : Tẩy nguồn cho 50 video gần nhất\n"
    "• <code>/clean_source all</code> : Tẩy toàn bộ video dính forward trong Topic Movie (tối đa 500 video)\n\n"
    "💡 <i>Mẹo: Lệnh luôn xử lý chuẩn xác trên Topic Movie đích (không bị gửi nhầm sang topic bot)!</i>"
)


async def execute_clean_source(client: Client, message: Message):
    """Quét các video dính forward trong Topic Movie đích, copy drop_author=True và xóa tin cũ"""
    text = (message.text or "").strip()
    tokens = text.split()[1:]
    
    count = 20
    topics = db.get_topic_destinations()
    group_id_str = topics.get("movie_group_id") or topics.get("group_id") or "-1004495574377"
    topic_movie_str = topics.get("topic_movie") or "317"

    try:
        dest_group_id = int(group_id_str)
        dest_topic_id = int(topic_movie_str)
    except ValueError:
        dest_group_id = -1004495574377
        dest_topic_id = 317

    if tokens:
        first = tokens[0].lower()
        if first in ["all", "full", "tatca"]:
            count = 500
        elif first.isdigit():
            count = max(1, min(int(first), 500))
        elif first in ["help", "huongdan", "?"]:
            await message.reply_text(CLEAN_SOURCE_HELP_TEXT)
            return

        for t in tokens:
            if t.lower().startswith("topic:"):
                v = t.split(":", 1)[1].strip()
                if v.isdigit():
                    dest_topic_id = int(v)

    status_msg = await message.reply_text(
        f"🔍 Đang quét các video dính nhãn forward trong <b>Topic Movie</b> (Topic #{dest_topic_id})...\n"
        f"🎯 Mục tiêu: {count} video"
    )

    scan_limit = min(count * 6, 1200)
    matching_msg_ids = []

    # 1. Quét chuẩn xác các tin nhắn thuộc Topic Movie bằng get_discussion_replies
    try:
        async for m in user.get_discussion_replies(dest_group_id, dest_topic_id, limit=scan_limit):
            if m.id == status_msg.id or m.id == message.id:
                continue
            is_fwd = bool(m.forward_date or m.forward_from or m.forward_from_chat)
            if is_video_message(m) and is_fwd:
                matching_msg_ids.append(m.id)
                if len(matching_msg_ids) >= count:
                    break
    except Exception as exc:
        print(f"[get_discussion_replies error] {exc}, falling back to get_chat_history", flush=True)

    # 2. Fallback nếu get_discussion_replies không tìm thấy tin nhắn
    if not matching_msg_ids:
        try:
            async for m in user.get_chat_history(dest_group_id, limit=scan_limit):
                if m.id == status_msg.id or m.id == message.id:
                    continue
                m_top = get_message_topic_id(m)
                if dest_topic_id and m_top != dest_topic_id:
                    continue
                is_fwd = bool(m.forward_date or m.forward_from or m.forward_from_chat)
                if is_video_message(m) and is_fwd:
                    matching_msg_ids.append(m.id)
                    if len(matching_msg_ids) >= count:
                        break
        except Exception as e:
            await status_msg.edit_text(f"❌ Không thể đọc lịch sử tin nhắn Topic Movie: {e}")
            return

    if not matching_msg_ids:
        await status_msg.edit_text(f"ℹ️ Không tìm thấy video nào dính nhãn forward trong Topic Movie (#{dest_topic_id})!")
        return

    matching_msg_ids.reverse()
    total_found = len(matching_msg_ids)

    await status_msg.edit_text(
        f"⚡ <b>Tìm thấy {total_found} video dính nhãn forward trong Topic #{dest_topic_id}!</b>\n"
        f"🔄 Đang tiến hành làm sạch (Bỏ nhãn forward ➔ Chỉ giữ tag ➔ Xóa tin cũ)..."
    )

    try:
        chat_obj = await user.get_chat(dest_group_id)
        peer = await user.resolve_peer(chat_obj.id)
    except Exception:
        peer = await user.resolve_peer(dest_group_id)

    cleaned_total = 0
    error_count = 0
    start_time = time.time()
    last_update = 0.0

    for idx, mid in enumerate(matching_msg_ids, start=1):
        clean_tags = ""
        try:
            old_msg = await user.get_messages(dest_group_id, mid)
            if old_msg:
                clean_tags = extract_tags_only_caption(old_msg.caption or old_msg.text or "")
        except Exception:
            pass

        copied_ok = False
        try:
            await user.copy_message(
                chat_id=dest_group_id,
                from_chat_id=dest_group_id,
                message_id=mid,
                caption=clean_tags,
                reply_to_message_id=dest_topic_id
            )
            copied_ok = True
            cleaned_total += 1
            try:
                await user.delete_messages(chat_id=dest_group_id, message_ids=[mid])
            except Exception:
                pass
        except errors.FloodWait as fw:
            await asyncio.sleep(fw.value + 1)
            try:
                await user.copy_message(
                    chat_id=dest_group_id,
                    from_chat_id=dest_group_id,
                    message_id=mid,
                    caption=clean_tags,
                    reply_to_message_id=dest_topic_id
                )
                copied_ok = True
                cleaned_total += 1
                await user.delete_messages(chat_id=dest_group_id, message_ids=[mid])
            except Exception as e_retry:
                print(f"[Clean Retry Error {mid}] {e_retry}", flush=True)
        except Exception as err:
            try:
                drop_cap = (clean_tags == "")
                r = await user.invoke(
                    raw.functions.messages.ForwardMessages(
                        to_peer=peer,
                        from_peer=peer,
                        id=[mid],
                        random_id=[user.rnd_id()],
                        top_msg_id=dest_topic_id,
                        drop_author=True,
                        drop_media_captions=drop_cap
                    )
                )
                copied_ok = True
                cleaned_total += 1
                await user.delete_messages(chat_id=dest_group_id, message_ids=[mid])
                if clean_tags and hasattr(r, "updates"):
                    for u in r.updates:
                        msg_obj = getattr(u, "message", None)
                        if msg_obj and getattr(msg_obj, "id", None):
                            try:
                                await user.edit_message_caption(
                                    chat_id=dest_group_id,
                                    message_id=msg_obj.id,
                                    caption=clean_tags
                                )
                            except Exception:
                                pass
                            break
            except Exception as fwd_err:
                error_count += 1
                print(f"[Clean Forward/Edit Error {mid}] {fwd_err}", flush=True)

        if not copied_ok:
            error_count += 1

        now = time.time()
        if now - last_update > 2.5 or (cleaned_total + error_count) == total_found:
            last_update = now
            pct = int((cleaned_total + error_count) / total_found * 100)
            try:
                await status_msg.edit_text(
                    f"⚡ <b>Đang tẩy sạch nguồn & lọc tag ({cleaned_total}/{total_found} - {pct}%):</b>\n"
                    f"📂 <b>Đích đến:</b> Topic Movie <code>#{dest_topic_id}</code>\n"
                    f"• Đã chuyển thành chính chủ (chỉ giữ tag) & xóa tin cũ: <b>{cleaned_total}</b>\n"
                    f"• Lỗi: <code>{error_count}</code>\n"
                    f"⏱ Thời gian: <code>{int(now - start_time)}s</code>"
                )
            except Exception:
                pass

        await asyncio.sleep(0.3)

    elapsed = int(time.time() - start_time)
    await status_msg.edit_text(
        f"✅ <b>HOÀN TẤT TẨY NGUỒN VIDEO!</b>\n"
        f"──────────────────────\n"
        f"📂 <b>Đích đến:</b> Topic Movie <code>#{dest_topic_id}</code>\n"
        f"🎬 <b>Tổng video đã làm sạch:</b> <code>{cleaned_total}/{total_found}</code>\n"
        f"⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
        f"⏱ <b>Thời gian:</b> <code>{elapsed}s</code>\n"
        f"💡 <i>Các video cũ đã được thay thế bằng video chính chủ chỉ giữ lại tag trong đúng Topic Movie!</i>"
    )


CLEAN_SOURCE_COMMANDS = ["clean_source", "strip_source", "purify", "tay_nguon", "xoanguon"]


@bot.on_message(filters.command(CLEAN_SOURCE_COMMANDS))
async def bot_cmd_clean_source(client: Client, message: Message):
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ Bạn không có quyền sử dụng lệnh này.")
        return
    await execute_clean_source(client, message)


@user.on_message((filters.me | filters.outgoing) & filters.command(CLEAN_SOURCE_COMMANDS, prefixes=["/", "."]))
async def user_cmd_clean_source(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith(("/", ".")):
        return
    await execute_clean_source(client, message)

