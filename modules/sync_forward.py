"""
MovieBot - Channel Video Forward & Synchronization Module
Handles:
1. /sync, /sync_vid (Copy Siêu Tốc - Server-side copy with drop_author=True and clean tags)
2. /reup, /sync_reup (Re-Upload Độc Quyền - Download & upload fresh video files)
3. Đồng bộ trực tiếp về đúng Nhóm / Topic hiện tại nơi người dùng gõ lệnh
4. Cơ chế Streaming Sync: Quét đến đâu forward/reup ngay tới đó (không chờ quét hết kênh)
5. Lưu vết lịch sử chống trùng lặp (Persistent Deduplication): Video nào đã forward rồi sẽ không bao giờ forward lại
"""
import os
import re
import html
import time
import asyncio
import logging
from pyrogram import Client, filters, raw, errors
from pyrogram.enums import ChatType
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery

import config
import db
from downloader import (
    get_video_metadata,
    generate_thumbnail,
)
from modules.utils import (
    format_time,
    format_bytes,
)
from modules.core import bot, user, CONTROL_CHATS, ALLOWED_GROUP_FILTER, ensure_userbot_in_chat

logger = logging.getLogger("MovieBot.Sync")
from modules.helpers import build_reply_keyboard
from modules.filters import (
    SyncFilter,
    parse_time_filter,
    parse_size_filter,
    parse_tag_filter,
    parse_tg_chat_identifier,
    get_message_duration,
    get_message_file_size,
    is_video_message,
    extract_tags_only_caption,
)

SYNC_TASK_STATE = {
    "is_running": False,
    "task": None,
    "cancel": False,
    "last_msg_key": None,
}


def get_current_topic_id(message: Message) -> int | None:
    """
    Lấy Topic ID (thread ID) hiện tại nơi người dùng gõ lệnh trong Supergroup Forum.
    - Nếu người dùng gõ lệnh trực tiếp trong Topic #X: trả về X.
    - Nếu người dùng reply vào 1 tin nhắn (ví dụ tin forward) nằm trong Topic #X: trả về X.
    - Nếu người dùng ở nhóm thường / chat riêng / Topic General không có thread: trả về None.
    """
    if not message:
        return None

    top_id = (
        getattr(message, "reply_to_top_message_id", None)
        or getattr(message, "message_thread_id", None)
        or getattr(message, "topic_id", None)
    )
    if top_id:
        return int(top_id)

    reply_id = getattr(message, "reply_to_message_id", None)
    if reply_id:
        reply_msg = getattr(message, "reply_to_message", None)
        if reply_msg:
            is_real_content_msg = bool(
                getattr(reply_msg, "forward_from_chat", None)
                or getattr(reply_msg, "forward_from", None)
                or getattr(reply_msg, "forward_sender_name", None)
                or getattr(reply_msg, "text", None)
                or getattr(reply_msg, "caption", None)
                or getattr(reply_msg, "media", None)
            )
            if is_real_content_msg:
                parent_top = (
                    getattr(reply_msg, "reply_to_top_message_id", None)
                    or getattr(reply_msg, "message_thread_id", None)
                    or getattr(reply_msg, "reply_to_message_id", None)
                )
                return int(parent_top) if parent_top else None
        return int(reply_id)

    return None


def extract_sync_params(message: Message):
    """
    Phân tích tham số cho lệnh /sync /reup /sync_channel kèm Bộ lọc (Filter) & Chế độ (copy / reup):
    Hỗ trợ:
      - Nguồn: @username, link t.me/..., chat_id, hoặc reply tin nhắn forward
      - Scope: 'channel' (mặc định), 'comments' (cmt/comment/group/bl), 'all' (kênh + bình luận)
      - Filter thời lượng: >15p, <60p, 15p-45p...
      - Filter từ khóa: naruto, "người nhện", contain:vietsub, kw:marvel, #hanhdong...
      - Filter dung lượng: >100mb, <2gb, size:>500m...
      - Limit: 30, limit:50...
      - Mode: copy hoặc reup
      - Force: force / resync (ép gửi lại cả những video đã từng sync trước đó)
    Trả về: (source_target, limit, sync_filter, is_cancel, show_help, sync_mode, target_scope, caption_mode, force_resync)
    """
    text = (message.text or "").strip()

    # Tách token thông minh, giữ nguyên chuỗi trong ngoặc kép "..." hoặc '...' hoặc “...”
    pattern = r'(\w+:(?:"[^"]*"|\'[^\']*\'|“[^”]*”|[^\s]+))|"([^"]*)"|\'([^\']*)\'|“([^”]*)”|(\S+)'
    tokens = []
    for m in re.finditer(pattern, text):
        v = m.group(1) or m.group(2) or m.group(3) or m.group(4) or m.group(5)
        if v:
            tokens.append(v.strip())

    if len(tokens) >= 2 and tokens[1].lower() in ["cancel", "stop", "huy", "dung"]:
        return None, None, None, True, False, "copy", "channel", "tags", False

    source_target = None
    limit = None
    sync_filter = SyncFilter()
    sync_mode = "copy"
    target_scope = "channel"
    caption_mode = None  # None nghĩa là dùng cấu hình mặc định trong database ("tags" hoặc "full")
    force_resync = False

    # Nhận diện chế độ qua tên lệnh gọi
    cmd_token = tokens[0].lstrip("/.!").split("@")[0].lower() if tokens else ""
    if cmd_token in ["reup", "sync_reup"]:
        sync_mode = "reup"

    reply_msg = message.reply_to_message
    if reply_msg:
        if reply_msg.forward_from_chat:
            source_target = reply_msg.forward_from_chat.id
        elif reply_msg.forward_from:
            source_target = reply_msg.forward_from.id
        elif reply_msg.text or reply_msg.caption:
            m_link = re.search(r"t(?:elegram)?\.me/(?:c/(\d+)|([A-Za-z0-9_]+))", reply_msg.text or reply_msg.caption or "")
            if m_link:
                if m_link.group(1):
                    source_target = int(f"-100{m_link.group(1)}")
                elif m_link.group(2):
                    source_target = f"@{m_link.group(2)}"

    for token_str in tokens[1:]:
        token_clean = token_str.strip()
        if not token_clean:
            continue

        token_lower = token_clean.lower()

        # Tùy chọn ép đồng bộ lại từ đầu (bỏ qua lịch sử chống trùng)
        if token_lower in ["force", "resync", "all_again", "guilai", "gui_lai"]:
            force_resync = True
            continue

        # Tùy chọn Caption: Giữ nguyên bài viết vs Chỉ giữ lại Tag
        if token_lower in [
            "keep_msg", "keepmsg", "full_msg", "fullmsg", "full", "msg", "message",
            "giutin", "giu_tin", "giubai", "giu_bai", "giu_msg", "keep_text",
            "caption:full", "caption:msg", "cap:full", "cap:msg"
        ]:
            caption_mode = "full"
            continue
        elif token_lower in [
            "only_tags", "onlytags", "tag_only", "tagsonly", "tags", "tag",
            "chitag", "chi_tag", "caption:tags", "caption:tag", "cap:tags", "cap:tag"
        ]:
            caption_mode = "tags"
            continue

        if token_lower in ["reup", "mode:reup", "upload"]:
            sync_mode = "reup"
            continue
        elif token_lower in ["copy", "mode:copy", "forward"]:
            sync_mode = "copy"
            continue

        if token_lower in ["cmt", "comment", "comments", "bl", "binhluan", "group", "discuss", "thaoluan"]:
            target_scope = "comments"
            continue
        elif token_lower in ["all", "both", "tatca", "tat_ca"]:
            target_scope = "all"
            continue

        if token_lower.startswith("limit:"):
            v = token_clean[6:].strip().strip('"\'“”')
            if v.isdigit():
                limit = int(v)
                continue
        elif token_clean.isdigit() and int(token_clean) < 100000:
            if limit is None:
                limit = int(token_clean)
                continue

        t_res = parse_time_filter(token_clean)
        if t_res:
            min_s, max_s = t_res
            if min_s is not None:
                sync_filter.min_duration = min_s
            if max_s is not None:
                sync_filter.max_duration = max_s
            continue

        s_res = parse_size_filter(token_clean)
        if s_res:
            min_b, max_b = s_res
            if min_b is not None:
                sync_filter.min_size = min_b
            if max_b is not None:
                sync_filter.max_size = max_b
            continue

        # Nhận diện kênh/group nguồn
        if not source_target:
            if (
                token_clean.startswith(("@", "-100", "-")) or
                "t.me/" in token_clean or
                "telegram.me/" in token_clean or
                token_lower in ["me", "saved", "saved_messages"]
            ):
                source_target = parse_tg_chat_identifier(token_clean)
                continue

        # Nhận diện tag/keyword có tiền tố (kw:, contain:, tag:, find:...)
        tag_res = parse_tag_filter(token_clean)
        if tag_res:
            sync_filter.keywords.extend(tag_res)
            continue

        # Nhận diện hashtag (#hanhdong)
        if token_clean.startswith("#") and len(token_clean) > 1:
            sync_filter.keywords.append(token_clean)
            continue

        # Mặc định: Từ khóa tìm kiếm tự do trong caption / text / tên file (contain match)
        val = token_clean.strip('"\'“”')
        if val:
            sync_filter.keywords.append(val)

    if not caption_mode:
        caption_mode = db.get_setting("sync_caption_mode", "tags")

    if not source_target:
        return None, None, None, False, True, sync_mode, target_scope, caption_mode, force_resync

    return source_target, limit, sync_filter, False, False, sync_mode, target_scope, caption_mode, force_resync


SYNC_HELP_TEXT = (
    "📖 <b>HƯỚNG DẪN ĐỒNG BỘ VIDEO VỀ CHAT / TOPIC HIỆN TẠI:</b>\n"
    "──────────────────────\n"
    "• Dùng <code>/sync</code> hoặc <code>/reup</code> ở đâu ➔ kéo video về <b>đúng Nhóm / Topic đó</b>!\n"
    "• ⚡ <b>Quét đến đâu gửi ngay tới đó</b> (không cần chờ quét hết kênh).\n"
    "• 🛡 <b>Chống trùng lặp tự động:</b> Video nào đã từng forward về đây sẽ tự động bỏ qua ở các lần chạy sau!\n\n"
    "⚡ <b>Chế độ 1: COPY SIÊU TỐC (Mặc định - Khuyên dùng)</b>\n"
    "• Xóa sạch nhãn 'Đã chuyển tiếp từ', hiển thị 100% do bạn gửi.\n"
    "• Cú pháp: <code>/sync @ten_kenh &gt;15p</code>\n\n"
    "💾 <b>Chế độ 2: RE-UPLOAD ĐỘC QUYỀN (Tải về máy ➔ Upload mới)</b>\n"
    "• Tải file về và đăng lại mới hoàn toàn, vượt qua các kênh Chống Copy.\n"
    "• Cú pháp: <code>/reup @ten_kenh 10</code> hoặc <code>/sync @ten_kenh reup &gt;30p 10</code>\n\n"
    "📝 <b>TÙY CHỌN CAPTION / NỘI DUNG TIN NHẮN:</b>\n"
    "• <b>Giữ nguyên bài viết (Full Message):</b> <code>keep_msg</code> hoặc <code>full</code> hoặc <code>giutin</code>\n"
    "  👉 <i>Ví dụ:</i> <code>/sync @ten_kenh full &gt;15p</code>\n"
    "• <b>Chỉ lọc giữ Hashtag (#tag):</b> <code>only_tags</code> hoặc <code>tags</code> hoặc <code>chitag</code>\n"
    "  👉 <i>Ví dụ:</i> <code>/sync @ten_kenh tags &gt;15p</code>\n"
    "• 💡 <i>Cài đặt mặc định bằng nút bấm:</i> <code>/sync_caption</code>\n\n"
    "👉 <b>Cách dùng nhanh (Gõ tại Topic/Nhóm muốn nhận video):</b>\n"
    "1. <b>Reply (Trả lời)</b> 1 tin nhắn đã forward từ kênh nguồn:\n"
    "   • <code>/sync &gt;15p</code> <i>(Copy phim dài trên 15 phút về topic hiện tại)</i>\n"
    "   • <code>/sync full &gt;15p</code> <i>(Copy và giữ nguyên vẹn nội dung bài viết)</i>\n"
    "   • <code>/sync vietsub 20</code> <i>(Lấy 20 phim mới chứa từ khóa 'vietsub')</i>\n"
    "   • <code>/reup 10</code> <i>(Tải và reup mới hoàn toàn 10 phim)</i>\n"
    "2. <b>Gõ trực tiếp Link hoặc Username kèm Bộ lọc:</b>\n"
    "   • <code>/sync @ten_kenh full vietsub &gt;15p 30</code>\n"
    "   • <code>/reup @ten_kenh cmt &gt;10p 10</code> <i>(Quét kho phim trong Nhóm bình luận / Thảo luận liên kết)</i>\n"
    "   • <code>/reup @ten_kenh all &gt;10p 10</code> <i>(Quét cả Kênh chính + Nhóm bình luận)</i>\n"
    "   • <code>/sync @ten_kenh force</code> <i>(Thêm <code>force</code> nếu muốn ép gửi lại cả video cũ đã từng sync)</i>\n\n"
    "🎯 <b>Các loại bộ lọc:</b>\n"
    "• 🔍 <b>Từ khóa:</b> <code>vietsub</code>, <code>\"người nhện\"</code>, <code>contain:marvel</code>, <code>#hanhdong</code>\n"
    "• ⏱ <b>Thời lượng:</b> <code>&gt;15p</code>, <code>&gt;1h</code>, <code>&lt;60p</code>, <code>15p-45p</code>\n"
    "• 💬 <b>Phạm vi:</b> <code>cmt</code> <i>(quét bình luận/thảo luận)</i>, <code>all</code> <i>(kênh + bình luận)</i>\n"
    "• 📦 <b>Dung lượng:</b> <code>&gt;100mb</code>, <code>&lt;2gb</code>, <code>size:&gt;500m</code>\n"
    "• 🔢 <b>Giới hạn số lượng:</b> <code>30</code> hoặc <code>limit:30</code>\n"
    "🛑 <i>Dừng tiến trình bất kỳ lúc nào: <code>/sync cancel</code></i>\n"
)
SYNC_VID_HELP_TEXT = SYNC_HELP_TEXT


async def execute_sync_video_process(responder_client: Client, message: Message, fallback_chat_id: int | str = None):
    """Xử lý đồng bộ / forward video trực tiếp khi quét (Streaming Sync) và chống gửi trùng lặp"""
    global SYNC_TASK_STATE

    # Khử trùng lặp nếu cả Bot và Userbot cùng bắt được 1 tin nhắn lệnh trong nhóm
    msg_key = (message.chat.id if message.chat else 0, message.id)
    if SYNC_TASK_STATE.get("last_msg_key") == msg_key:
        return
    SYNC_TASK_STATE["last_msg_key"] = msg_key

    source_target, limit, sync_filter, is_cancel, show_help, sync_mode, target_scope, caption_mode, force_resync = extract_sync_params(message)

    if is_cancel:
        if SYNC_TASK_STATE["is_running"]:
            SYNC_TASK_STATE["cancel"] = True
            await message.reply_text("🛑 Đã gửi tín hiệu dừng đồng bộ video!")
        else:
            await message.reply_text("ℹ️ Hiện không có tiến trình đồng bộ nào đang chạy.")
        return

    if show_help or not source_target:
        cap_curr = db.get_setting("sync_caption_mode", "tags")
        cap_badge = "📝 Giữ nguyên bài viết" if cap_curr == "full" else "🏷 Chỉ giữ Tag"
        help_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"⚙️ Tùy chọn Caption hiện tại: {cap_badge}", callback_data="open_sync_cap_menu")],
            [InlineKeyboardButton("❌ Đóng", callback_data="kp_close")]
        ])
        await message.reply_text(SYNC_VID_HELP_TEXT, reply_markup=help_markup)
        return

    if SYNC_TASK_STATE["is_running"]:
        await message.reply_text("⚠️ Đang có một tiến trình đồng bộ đang chạy dở! Gõ <code>/sync cancel</code> để dừng.")
        return

    # Kiểm tra tránh nguồn trùng đích
    if str(source_target) == str(message.chat.id) and target_scope != "comments":
        await message.reply_text(
            "⚠️ <b>Kênh/nhóm nguồn trùng với nơi nhận video!</b>\n\n"
            "👉 Hãy chỉ định rõ Kênh/Nhóm nguồn cần lấy video, ví dụ:\n"
            "• <code>/sync @kenh_nguon 20</code>\n"
            "• Hoặc Reply vào 1 tin nhắn đã forward từ kênh nguồn rồi gõ <code>/sync 20</code>"
        )
        return

    # Đích đến là chính Chat và Topic hiện tại nơi người dùng gõ lệnh /sync
    target_group_id = message.chat.id
    target_topic_id = get_current_topic_id(message)
    dest_key = f"{target_group_id}:{target_topic_id or 0}"
    dest_chat_title = message.chat.title or message.chat.first_name or str(target_group_id)
    if target_topic_id:
        dest_short_label = f"{html.escape(dest_chat_title)} (Topic #{target_topic_id})"
        topic_line_info = f"\n🧵 <b>Topic đích:</b> <code>#{target_topic_id}</code>"
    else:
        dest_short_label = html.escape(dest_chat_title)
        topic_line_info = ""

    # Đảm bảo Userbot có thể resolve và truy cập nhóm đích (nếu là group/supergroup/channel)
    if isinstance(target_group_id, int) and target_group_id < 0:
        await ensure_userbot_in_chat(target_group_id)

    check_msg = await message.reply_text("⏳ Đang kết nối và kiểm tra kênh nguồn...")
    try:
        # Nếu là username hoặc invite link: cho Userbot tham gia trước để nạp access_hash
        if isinstance(source_target, str) and not str(source_target).startswith("-100"):
            try:
                await user.join_chat(source_target)
            except errors.UserAlreadyParticipant:
                pass
            except Exception:
                pass

        src_chat = await user.get_chat(source_target)
        actual_source_id = src_chat.id
        source_title = src_chat.title or src_chat.first_name or str(src_chat.id)
        source_username = f"@{src_chat.username}" if getattr(src_chat, "username", None) else ""
        has_protected = getattr(src_chat, "has_protected_content", False)
        linked_chat = getattr(src_chat, "linked_chat", None)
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

    # Xử lý phạm vi quét: Channel vs Comments (Nhóm thảo luận) vs All
    sources_to_scan = []
    scope_desc = "Kênh chính"
    if target_scope == "comments":
        if linked_chat:
            actual_source_id = linked_chat.id
            source_title = f"{linked_chat.title or 'Nhóm thảo luận'} [Bình luận của {src_chat.title or src_chat.id}]"
            has_protected = getattr(linked_chat, "has_protected_content", False)
            sources_to_scan.append((linked_chat.id, source_title))
            scope_desc = "💬 Nhóm bình luận / Thảo luận liên kết"
        else:
            await check_msg.edit_text(
                f"❌ Kênh <b>{html.escape(source_title)}</b> không có Nhóm thảo luận / Khu bình luận liên kết nào!"
            )
            return
    elif target_scope == "all" and linked_chat:
        sources_to_scan.append((actual_source_id, f"{source_title} [Kênh chính]"))
        sources_to_scan.append((linked_chat.id, f"{linked_chat.title or 'Nhóm bình luận'} [Bình luận]"))
        if getattr(linked_chat, "has_protected_content", False):
            has_protected = True
        scope_desc = "🔥 Cả Kênh chính & Nhóm bình luận"
    else:
        sources_to_scan.append((actual_source_id, source_title))

    if has_protected and sync_mode == "copy":
        mode_notice = "\n⚠️ <i>Nguồn này bật Chống sao chép. Nếu Telegram chặn, hãy dùng lệnh <code>/reup</code>!</i>"
    else:
        mode_notice = ""

    linked_info = ""
    if linked_chat and target_scope == "channel":
        linked_info = f"\n💬 <b>Nhóm thảo luận:</b> <code>{linked_chat.title}</code> (Thêm <code>cmt</code> hoặc <code>all</code> để quét cả bình luận)"

    limit_desc = f" (Tối đa: <b>{limit} phim mới</b>)" if limit else " (Toàn bộ video mới)"
    filter_summary = sync_filter.get_summary() if sync_filter else "Không lọc"
    filter_block = f"\n🔍 <b>Bộ lọc:</b> {filter_summary}" if not sync_filter.is_empty() else ""
    mode_label = "⚡ <b>Copy Siêu Tốc</b> (Quét đến đâu gửi ngay tới đó)" if sync_mode == "copy" else "💾 <b>Re-Upload Độc Quyền</b> (Quét đến đâu tải & upload ngay tới đó)"
    cap_label = "📝 Giữ nguyên bài viết" if caption_mode == "full" else "🏷 Chỉ giữ lại Hashtag"

    status_msg = await check_msg.edit_text(
        f"🔄 <b>ĐỒNG BỘ TRỰC TIẾP ➔ {dest_short_label}</b>\n"
        f"──────────────────────\n"
        f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b> {source_username} (<code>{actual_source_id}</code>)\n"
        f"⚙️ <b>Cơ chế:</b> {mode_label}\n"
        f"📝 <b>Caption:</b> {cap_label}\n"
        f"🎯 <b>Chế độ:</b> {scope_desc}{limit_desc}{filter_block}{linked_info}\n"
        f"👥 <b>Nơi nhận:</b> <b>{html.escape(dest_chat_title)}</b> (<code>{target_group_id}</code>){topic_line_info}{mode_notice}\n"
        f"⏳ Đang vừa quét vừa chuyển video trực tiếp...",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
        ]])
    )

    async def _run_sync():
        SYNC_TASK_STATE["is_running"] = True
        SYNC_TASK_STATE["cancel"] = False
        scanned_count = 0
        forwarded_count = 0
        skipped_synced_count = 0
        error_count = 0
        start_time = time.time()
        last_update = 0.0
        is_restricted_err = False

        try:
            # Nạp danh sách các video đã từng forward về đích này để không gửi trùng lặp
            synced_msg_pairs, synced_file_uids = db.get_synced_video_keys(dest_key)
            seen_keys = set()

            to_peer = None
            try:
                chat_obj = await user.get_chat(target_group_id)
                to_peer = await user.resolve_peer(chat_obj.id)
            except Exception as e_res:
                logger.warning(f"[Sync] Userbot resolve peer {target_group_id} chưa thành công: {e_res}. Đang đảm bảo Userbot trong nhóm...")
                if isinstance(target_group_id, int) and target_group_id < 0:
                    await ensure_userbot_in_chat(target_group_id)
                try:
                    to_peer = await user.resolve_peer(target_group_id)
                except Exception:
                    try:
                        to_peer = await bot.resolve_peer(target_group_id)
                    except Exception:
                        to_peer = None

            if sync_mode == "reup":
                os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)

            limit_str = f"/{limit}" if limit else ""
            cap_note = "Giữ nguyên bài viết" if caption_mode == "full" else "Chỉ giữ lại tag"

            for s_id, s_name in sources_to_scan:
                if SYNC_TASK_STATE["cancel"] or is_restricted_err:
                    break
                if limit and forwarded_count >= limit:
                    break

                s_str = f" ({s_name})" if len(sources_to_scan) > 1 else ""

                async for msg in user.get_chat_history(s_id):
                    if SYNC_TASK_STATE["cancel"] or is_restricted_err:
                        break
                    if limit and forwarded_count >= limit:
                        break

                    scanned_count += 1

                    # Nếu không phải video hoặc không khớp bộ lọc -> chỉ cập nhật tiến độ quét định kỳ
                    if not is_video_message(msg) or not sync_filter.matches(msg):
                        now = time.time()
                        if now - last_update > 3.5:
                            last_update = now
                            skip_line = f"\n⏭ <b>Đã bỏ qua (đã gửi trước đó):</b> <code>{skipped_synced_count}</code> video" if skipped_synced_count > 0 else ""
                            try:
                                await status_msg.edit_text(
                                    f"⚡ <b>Đang quét & đồng bộ trực tiếp về {dest_short_label}:</b>\n"
                                    f"──────────────────────\n"
                                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>{s_str}\n"
                                    f"🔍 <b>Đã duyệt:</b> <code>{scanned_count}</code> tin nhắn\n"
                                    f"🎬 <b>Đã gửi thành công:</b> <code>{forwarded_count}{limit_str}</code> video{skip_line}\n"
                                    f"📝 <b>Caption:</b> <i>{cap_note}</i> | ⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                                    f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                                    reply_markup=InlineKeyboardMarkup([[
                                        InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                    ]])
                                )
                            except Exception:
                                pass
                        continue

                    # Tạo khóa nhận diện duy nhất của video để chống gửi trùng
                    f_uid = getattr(msg.video, "file_unique_id", None) or getattr(msg.document, "file_unique_id", None)
                    dedup_key = f_uid if f_uid else f"dur:{get_message_duration(msg)}_size:{get_message_file_size(msg)}"

                    # Kiểm tra xem video này đã từng được forward về đích trong các lần chạy trước chưa
                    if not force_resync and ((s_id, msg.id) in synced_msg_pairs or (dedup_key and dedup_key in synced_file_uids)):
                        skipped_synced_count += 1
                        now = time.time()
                        if now - last_update > 3.5:
                            last_update = now
                            try:
                                await status_msg.edit_text(
                                    f"⚡ <b>Đang quét & đồng bộ trực tiếp về {dest_short_label}:</b>\n"
                                    f"──────────────────────\n"
                                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>{s_str}\n"
                                    f"🔍 <b>Đã duyệt:</b> <code>{scanned_count}</code> tin nhắn\n"
                                    f"🎬 <b>Đã gửi thành công:</b> <code>{forwarded_count}{limit_str}</code> video\n"
                                    f"⏭ <b>Đã bỏ qua (đã gửi trước đó):</b> <code>{skipped_synced_count}</code> video\n"
                                    f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                                    reply_markup=InlineKeyboardMarkup([[
                                        InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                    ]])
                                )
                            except Exception:
                                pass
                        continue

                    # Khử trùng lặp nội bộ giữa kênh chính và nhóm thảo luận trong cùng 1 lần chạy
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)

                    raw_c = msg.caption or msg.text or ""
                    if caption_mode == "full":
                        final_c = raw_c[:2000] if len(raw_c) > 2000 else raw_c
                    else:
                        final_c = extract_tags_only_caption(raw_c)

                    vid_id = msg.id
                    vid_chat_id = s_id

                    # ==========================================================
                    # QUÉT ĐẾN ĐÂU -> FORWARD / RE-UPLOAD NGAY TỚI ĐÓ
                    # ==========================================================
                    if sync_mode == "copy":
                        copied_ok = False
                        target_caption = None if caption_mode == "full" else (final_c if final_c else "")
                        copy_kwargs = {
                            "chat_id": target_group_id,
                            "from_chat_id": vid_chat_id,
                            "message_id": vid_id,
                            "caption": target_caption,
                        }
                        if target_topic_id is not None:
                            copy_kwargs["reply_to_message_id"] = target_topic_id

                        # Cách 1: Ưu tiên copy_message để vừa xóa nhãn forward vừa áp dụng caption_mode
                        try:
                            await user.copy_message(**copy_kwargs)
                            forwarded_count += 1
                            copied_ok = True
                        except errors.FloodWait as fw:
                            await asyncio.sleep(fw.value + 1)
                            try:
                                await user.copy_message(**copy_kwargs)
                                forwarded_count += 1
                                copied_ok = True
                            except Exception as e_retry:
                                logger.error(f"[Sync copy retry error {vid_id}] {e_retry}")
                        except errors.ChatForwardsRestricted:
                            is_restricted_err = True
                            break
                        except Exception:
                            # Fallback 1: Thử dùng bot.copy_message nếu có thể
                            try:
                                await bot.copy_message(**copy_kwargs)
                                forwarded_count += 1
                                copied_ok = True
                            except Exception:
                                # Fallback 2: ForwardMessages qua raw API
                                try:
                                    from_peer = await user.resolve_peer(vid_chat_id)
                                    drop_cap = (caption_mode == "tags" and not final_c)
                                    fwd_kwargs = {
                                        "to_peer": to_peer,
                                        "from_peer": from_peer,
                                        "id": [vid_id],
                                        "random_id": [user.rnd_id()],
                                        "drop_author": True,
                                        "drop_media_captions": drop_cap,
                                    }
                                    if target_topic_id is not None:
                                        fwd_kwargs["top_msg_id"] = target_topic_id

                                    r = await user.invoke(
                                        raw.functions.messages.ForwardMessages(**fwd_kwargs)
                                    )
                                    forwarded_count += 1
                                    copied_ok = True
                                    if caption_mode == "tags" and final_c and hasattr(r, "updates"):
                                        for u in r.updates:
                                            msg_obj = getattr(u, "message", None)
                                            if msg_obj and getattr(msg_obj, "id", None):
                                                try:
                                                    await user.edit_message_caption(
                                                        chat_id=target_group_id,
                                                        message_id=msg_obj.id,
                                                        caption=final_c
                                                    )
                                                except Exception:
                                                    pass
                                                break
                                except errors.ChatForwardsRestricted:
                                    is_restricted_err = True
                                    break
                                except Exception as fwd_err:
                                    error_count += 1
                                    logger.error(f"[Sync Copy/Forward Error {vid_id}] {fwd_err}")

                        if copied_ok:
                            # Lưu vết vĩnh viễn vào SQLite để lần sau không bao giờ forward lại video này
                            db.record_synced_video(dest_key, vid_chat_id, vid_id, dedup_key)
                            synced_msg_pairs.add((vid_chat_id, vid_id))
                            if dedup_key:
                                synced_file_uids.add(dedup_key)
                        elif not is_restricted_err:
                            error_count += 1

                        now = time.time()
                        if now - last_update > 6.0 or (limit and forwarded_count >= limit):
                            last_update = now
                            skip_line = f"\n⏭ <b>Đã bỏ qua (đã gửi trước đó):</b> <code>{skipped_synced_count}</code> video" if skipped_synced_count > 0 else ""
                            try:
                                await status_msg.edit_text(
                                    f"⚡ <b>Đang Copy Siêu Tốc trực tiếp về {dest_short_label}:</b>\n"
                                    f"──────────────────────\n"
                                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>{s_str}\n"
                                    f"🔍 <b>Đã duyệt:</b> <code>{scanned_count}</code> tin nhắn\n"
                                    f"🎬 <b>Đã gửi thành công:</b> <code>{forwarded_count}{limit_str}</code> video{skip_line}\n"
                                    f"📝 <b>Caption:</b> <i>{cap_note}</i> | ⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                                    f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                                    reply_markup=InlineKeyboardMarkup([[
                                        InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                    ]])
                                )
                            except Exception:
                                pass

                        # Nhịp nghỉ thông minh (Adaptive Anti-Flood Pacing) bảo vệ tài khoản Userbot khi kéo hàng nghìn video:
                        # - 20 video đầu (burst): 0.8s/video
                        # - 21 -> 100 video: 1.5s/video
                        # - Trên 100 video: 2.2s/video + nghỉ giải lao 5s sau mỗi 50 video để tránh chạm ngưỡng FloodWait liên hoàn
                        if forwarded_count > 0 and forwarded_count % 50 == 0:
                            await asyncio.sleep(5.0)
                        elif forwarded_count <= 20:
                            await asyncio.sleep(0.8)
                        elif forwarded_count <= 100:
                            await asyncio.sleep(1.5)
                        else:
                            await asyncio.sleep(2.2)

                    else:
                        # sync_mode == "reup" (Tải về -> Upload mới hoàn toàn ngay khi quét thấy)
                        temp_file = None
                        thumb_file = None
                        reup_ok = False
                        try:
                            caption = final_c
                            file_size = get_message_file_size(msg)
                            duration_hint = get_message_duration(msg)
                            size_str = f" ({format_bytes(file_size)})" if file_size > 0 else ""
                            skip_line = f"\n⏭ <b>Đã bỏ qua (đã gửi trước đó):</b> <code>{skipped_synced_count}</code> video" if skipped_synced_count > 0 else ""

                            now = time.time()
                            try:
                                await status_msg.edit_text(
                                    f"💾 <b>Đang Re-Upload trực tiếp về {dest_short_label}:</b>\n"
                                    f"──────────────────────\n"
                                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>{s_str}\n"
                                    f"📥 <i>Đang tải video #{forwarded_count + 1}{limit_str} từ Telegram về máy{size_str}...</i>\n"
                                    f"🎬 <b>Đã gửi thành công:</b> <code>{forwarded_count}{limit_str}</code>{skip_line} | ⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
                                    f"⏱ <b>Thời gian:</b> <code>{int(now - start_time)}s</code>",
                                    reply_markup=InlineKeyboardMarkup([[
                                        InlineKeyboardButton("🛑 Dừng đồng bộ", callback_data="cancel_sync_saved")
                                    ]])
                                )
                            except Exception:
                                pass

                            safe_prefix = f"reup_{vid_id}_{int(time.time())}"
                            target_temp = os.path.join(config.DOWNLOAD_DIR, f"{safe_prefix}.mp4")
                            temp_file = await user.download_media(msg, file_name=target_temp)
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
                                    f"💾 <b>Đang Re-Upload trực tiếp về {dest_short_label}:</b>\n"
                                    f"──────────────────────\n"
                                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>{s_str}\n"
                                    f"📤 <i>Đang tải video #{forwarded_count + 1}{limit_str} lên {dest_short_label}{size_str}...</i>\n"
                                    f"🎬 <b>Đã gửi thành công:</b> <code>{forwarded_count}{limit_str}</code>{skip_line} | ⚠️ <b>Lỗi:</b> <code>{error_count}</code>\n"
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
                            }
                            if target_topic_id is not None:
                                upload_kwargs["reply_to_message_id"] = target_topic_id

                            chosen_engine = db.get_uploader_engine()
                            if str(target_group_id).lower() == "me":
                                uploader = user
                            elif chosen_engine == "user":
                                uploader = user
                            else:
                                uploader = bot if bot else user

                            secondary_uploader = None
                            if str(target_group_id).lower() != "me":
                                secondary_uploader = user if uploader == bot else (bot if bot else None)

                            try:
                                await uploader.send_video(**upload_kwargs)
                                forwarded_count += 1
                                reup_ok = True
                            except Exception as upload_err:
                                fallback_done = False
                                if secondary_uploader is not None:
                                    try:
                                        await secondary_uploader.send_video(**upload_kwargs)
                                        forwarded_count += 1
                                        reup_ok = True
                                        fallback_done = True
                                    except Exception as se:
                                        if "reply_to_message_id" in upload_kwargs:
                                            upload_kwargs.pop("reply_to_message_id", None)
                                            await secondary_uploader.send_video(**upload_kwargs)
                                            forwarded_count += 1
                                            reup_ok = True
                                            fallback_done = True
                                        else:
                                            raise se
                                if not fallback_done:
                                    if "reply_to_message_id" in upload_kwargs:
                                        upload_kwargs.pop("reply_to_message_id", None)
                                        await uploader.send_video(**upload_kwargs)
                                        forwarded_count += 1
                                        reup_ok = True
                                    else:
                                        raise upload_err

                            if reup_ok:
                                db.record_synced_video(dest_key, vid_chat_id, vid_id, dedup_key)
                                synced_msg_pairs.add((vid_chat_id, vid_id))
                                if dedup_key:
                                    synced_file_uids.add(dedup_key)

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

                        await asyncio.sleep(1.5)

            if is_restricted_err:
                await status_msg.edit_text(
                    f"❌ <b>BỊ CHẶN BỞI TELEGRAM (RESTRICTED CONTENT)</b>\n"
                    f"──────────────────────\n"
                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                    f"⚠️ Nguồn này đã bật <b>Chống sao chép (Restrict Saving Content)</b> nên không thể dùng <code>/sync</code> (Copy Siêu Tốc)!\n\n"
                    f"💡 <b>Giải pháp tối ưu:</b> Hãy dùng lệnh <b><code>/reup</code></b>:\n"
                    f"👉 <code>/reup {source_target} {target_scope if target_scope != 'channel' else ''} ...</code>\n"
                    f"<i>(Hệ thống sẽ tải file gốc về máy và Re-Upload mới hoàn toàn về {dest_short_label}, vượt 100% cơ chế chống copy của Telegram!)</i>"
                )
                return

            if SYNC_TASK_STATE["cancel"]:
                skip_info = f"\n⏭ <b>Đã bỏ qua (trùng):</b> <code>{skipped_synced_count}</code> video" if skipped_synced_count > 0 else ""
                await status_msg.edit_text(
                    f"🛑 <b>ĐÃ DỪNG ĐỒNG BỘ THEO YÊU CẦU!</b>\n"
                    f"──────────────────────\n"
                    f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                    f"🔍 <b>Đã duyệt:</b> <code>{scanned_count}</code> tin nhắn\n"
                    f"🎬 <b>Đã gửi thành công:</b> <code>{forwarded_count}</code> video{skip_info}\n"
                    f"📂 <b>Đích đến:</b> {dest_short_label}"
                )
                return

            if forwarded_count == 0 and error_count == 0:
                if skipped_synced_count > 0:
                    await status_msg.edit_text(
                        f"✅ <b>KHÔNG CÓ VIDEO MỚI (TẤT CẢ ĐÃ ĐỒNG BỘ TRƯỚC ĐÓ)!</b>\n"
                        f"──────────────────────\n"
                        f"📍 <b>Nguồn quét:</b> <b>{html.escape(source_title)}</b>\n"
                        f"🔍 <b>Đã duyệt:</b> <code>{scanned_count}</code> tin nhắn\n"
                        f"⏭ <b>Đã bỏ qua:</b> <code>{skipped_synced_count}</code> video <i>(đã từng forward về {dest_short_label} trước đó)</i>\n"
                        f"🎬 <b>Video mới gửi thêm:</b> <code>0</code>\n\n"
                        f"💡 <i>Mẹo: Nếu bạn muốn ép gửi lại toàn bộ từ đầu, hãy thêm từ khóa <code>force</code> vào cuối lệnh!</i>"
                    )
                    return

                empty_reason = f" phù hợp với bộ lọc ({filter_summary})" if not sync_filter.is_empty() else ""
                linked_hint = ""
                if linked_chat and target_scope == "channel":
                    linked_hint = (
                        f"\n\n💡 <b>Mẹo phát hiện:</b> Kênh này có Nhóm thảo luận / Khu bình luận liên kết: <b>{html.escape(linked_chat.title or '')}</b>.\n"
                        f"👉 Thử dùng lệnh: <code>/{'reup' if sync_mode == 'reup' else 'sync'} {source_target} cmt ...</code> để quét kho phim trong phần bình luận!"
                    )
                await status_msg.edit_text(
                    f"ℹ️ Không tìm thấy video/phim nào{empty_reason} trong <b>{html.escape(source_title)}</b> (Đã duyệt {scanned_count} tin nhắn)!{linked_hint}"
                )
                return

            elapsed = int(time.time() - start_time)
            mode_lbl = "Copy Siêu Tốc (Chính chủ)" if sync_mode == "copy" else "Re-Upload Độc Quyền"
            filter_note = f"\n🔍 <b>Bộ lọc:</b> {filter_summary}" if not sync_filter.is_empty() else ""
            skip_summary = f"\n⏭ <b>Đã bỏ qua (đã sync trước đó):</b> <code>{skipped_synced_count}</code> video" if skipped_synced_count > 0 else ""
            linked_tip = ""
            if linked_chat and target_scope == "channel":
                linked_tip = (
                    f"\n\n💬 <b>Gợi ý thêm:</b> Kênh này có Nhóm thảo luận liên kết <b>{html.escape(linked_chat.title or '')}</b> (chứa bình luận & kho phim phụ).\n"
                    f"👉 Để đồng bộ kho phim trong bình luận, dùng: <code>/{'reup' if sync_mode=='reup' else 'sync'} {source_target} cmt ...</code>"
                )

            await status_msg.edit_text(
                f"✅ <b>HOÀN TẤT ĐỒNG BỘ VIDEO!</b>\n"
                f"──────────────────────\n"
                f"📍 <b>Nguồn quét:</b> <b>{html.escape(source_title)}</b>\n"
                f"⚡ <b>Cơ chế:</b> <b>{mode_lbl}</b>\n"
                f"📝 <b>Caption:</b> <b>{cap_label}</b>\n"
                f"🔍 <b>Đã duyệt:</b> <code>{scanned_count}</code> tin nhắn\n"
                f"🎬 <b>Tổng video mới thành công:</b> <code>{forwarded_count}</code>{skip_summary}{filter_note}\n"
                f"⚠️ <b>Thất bại:</b> <code>{error_count}</code>\n"
                f"⏱ <b>Tổng thời gian:</b> <code>{elapsed}s</code>\n"
                f"📂 <b>Đích đến:</b> {dest_short_label} (<code>{target_group_id}</code>){linked_tip}"
            )
        except Exception as e:
            logger.exception(f"[Sync] Lỗi trong tiến trình đồng bộ:")
            await status_msg.edit_text(f"❌ <b>Lỗi khi đồng bộ:</b> {html.escape(str(e))}")
        finally:
            SYNC_TASK_STATE["is_running"] = False
            SYNC_TASK_STATE["task"] = None
            SYNC_TASK_STATE["cancel"] = False

    SYNC_TASK_STATE["task"] = asyncio.create_task(_run_sync())


SYNC_COMMAND_NAMES = [
    "sync", "sync_vid", "sync_video", "sync_channel", "forward_channel", 
    "clone_channel", "sync_saved", "forward_saved", "sync_movie",
    "sync_reup", "reup"
]


@bot.on_message(filters.command(SYNC_COMMAND_NAMES))
async def bot_cmd_sync_vid(client: Client, message: Message):
    await execute_sync_video_process(client, message)


@user.on_message((filters.me | filters.outgoing) & filters.command(SYNC_COMMAND_NAMES, prefixes=["/", "."]))
async def user_cmd_sync_vid(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return
    await execute_sync_video_process(client, message)


@bot.on_callback_query(filters.regex(r"^cancel_sync_saved$"))
async def cb_cancel_sync_saved(client: Client, callback_query: CallbackQuery):
    global SYNC_TASK_STATE
    if SYNC_TASK_STATE["is_running"]:
        SYNC_TASK_STATE["cancel"] = True
        await callback_query.answer("Đang dừng đồng bộ...", show_alert=True)
    else:
        await callback_query.answer("Không có tiến trình nào đang chạy.", show_alert=False)


def get_sync_cap_menu_text_and_markup():
    curr_mode = db.get_setting("sync_caption_mode", "tags")
    mode_text = "📝 Giữ nguyên bài viết (Full Message)" if curr_mode == "full" else "🏷 Chỉ giữ lại Hashtag (Tags Only)"

    text = (
        "⚙️ <b>CÀI ĐẶT CAPTION ĐỒNG BỘ (/sync & /reup)</b>\n"
        "──────────────────────\n"
        "Chọn cách xử lý nội dung văn bản (Caption) kèm video khi đồng bộ về Chat/Topic hiện tại:\n\n"
        "1️⃣ <b>Giữ nguyên bài viết (Full Message):</b>\n"
        "• Giữ trọn nội dung bài viết, tiêu đề, mô tả gốc kèm media.\n"
        "• Phù hợp với kênh có tóm tắt phim, thông tin diễn viên, nội dung hay...\n\n"
        "2️⃣ <b>Chỉ giữ lại Hashtag (Tags Only):</b>\n"
        "• Tự động trích xuất và chỉ giữ lại các thẻ <code>#hashtag</code>.\n"
        "• Xóa sạch toàn bộ văn bản dài, link quảng cáo rác của kênh nguồn.\n\n"
        f"👉 <b>Chế độ mặc định hiện tại:</b> <b>{mode_text}</b>\n\n"
        "💡 <i>Bạn cũng có thể chỉ định tạm thời cho từng lệnh bằng cách thêm từ khóa <code>full</code> hoặc <code>tags</code> vào sau câu lệnh /sync.</i>"
    )

    check_full = "✅ " if curr_mode == "full" else ""
    check_tags = "✅ " if curr_mode == "tags" else ""

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{check_full}📝 Giữ nguyên bài", callback_data="sync_cap:full"),
            InlineKeyboardButton(f"{check_tags}🏷 Chỉ giữ Tag", callback_data="sync_cap:tags")
        ],
        [
            InlineKeyboardButton("📖 Hướng dẫn Sync", callback_data="open_sync_help"),
            InlineKeyboardButton("🔙 Quay lại Menu", callback_data="menu_help")
        ]
    ])
    return text, markup


@bot.on_callback_query(filters.regex(r"^open_sync_cap_menu$"))
async def cb_open_sync_cap_menu(client: Client, callback_query: CallbackQuery):
    text, markup = get_sync_cap_menu_text_and_markup()
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except Exception:
        pass
    await callback_query.answer()


@bot.on_callback_query(filters.regex(r"^open_sync_help$"))
async def cb_open_sync_help(client: Client, callback_query: CallbackQuery):
    cap_curr = db.get_setting("sync_caption_mode", "tags")
    cap_badge = "📝 Giữ nguyên bài viết" if cap_curr == "full" else "🏷 Chỉ giữ Tag"
    help_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"⚙️ Tùy chọn Caption hiện tại: {cap_badge}", callback_data="open_sync_cap_menu")],
        [InlineKeyboardButton("❌ Đóng", callback_data="kp_close")]
    ])
    try:
        await callback_query.message.edit_text(SYNC_VID_HELP_TEXT, reply_markup=help_markup)
    except Exception:
        pass
    await callback_query.answer()


@bot.on_callback_query(filters.regex(r"^sync_cap:(full|tags)$"))
async def cb_set_sync_caption_mode(client: Client, callback_query: CallbackQuery):
    new_mode = callback_query.matches[0].group(1)
    db.set_setting("sync_caption_mode", new_mode)

    toast = "Đã chọn: Giữ nguyên bài viết!" if new_mode == "full" else "Đã chọn: Chỉ giữ lại Tag!"
    await callback_query.answer(f"✅ {toast}", show_alert=False)

    text, markup = get_sync_cap_menu_text_and_markup()
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except Exception:
        pass


SYNC_CAPTION_COMMANDS = ["sync_caption", "sync_cap", "synccap", "sync_caption_mode"]


@bot.on_message(filters.command(SYNC_CAPTION_COMMANDS))
async def bot_cmd_sync_caption(client: Client, message: Message):
    text_content = getattr(message, "text", "") or ""
    parts = text_content.split()
    if len(parts) > 1:
        arg = parts[1].lower()
        if arg in ["full", "keep_msg", "giutin", "giu_tin", "1"]:
            db.set_setting("sync_caption_mode", "full")
            await message.reply_text("✅ Đã cài đặt mặc định: <b>📝 Giữ nguyên bài viết (Full Message)</b> khi /sync!")
            return
        elif arg in ["tags", "tag", "only_tags", "chitag", "chi_tag", "2"]:
            db.set_setting("sync_caption_mode", "tags")
            await message.reply_text("✅ Đã cài đặt mặc định: <b>🏷 Chỉ giữ lại Hashtag (Tags Only)</b> khi /sync!")
            return

    text, markup = get_sync_cap_menu_text_and_markup()
    await message.reply_text(text, reply_markup=markup)


@user.on_message((filters.me | filters.outgoing) & filters.command(SYNC_CAPTION_COMMANDS, prefixes=["/", "."]))
async def user_cmd_sync_caption(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return

    parts = raw_text.split()
    if len(parts) > 1:
        arg = parts[1].lower()
        if arg in ["full", "keep_msg", "giutin", "giu_tin", "1"]:
            db.set_setting("sync_caption_mode", "full")
            await message.reply_text("✅ Đã cài đặt mặc định: <b>📝 Giữ nguyên bài viết (Full Message)</b> khi /sync!")
            return
        elif arg in ["tags", "tag", "only_tags", "chitag", "chi_tag", "2"]:
            db.set_setting("sync_caption_mode", "tags")
            await message.reply_text("✅ Đã cài đặt mặc định: <b>🏷 Chỉ giữ lại Hashtag (Tags Only)</b> khi /sync!")
            return

    text, markup = get_sync_cap_menu_text_and_markup()
    await message.reply_text(text, reply_markup=markup)
