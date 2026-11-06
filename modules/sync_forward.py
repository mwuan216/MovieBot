"""
MovieBot - Channel Video Forward & Synchronization Module
Handles:
1. /sync_vid (Copy Siêu Tốc - Server-side copy with drop_author=True and clean tags)
2. /reup, /sync_reup (Re-Upload Độc Quyền - Download & upload fresh video files)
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
    "cancel": False
}


def get_message_topic_id(message: Message):
    """Xác định chính xác Forum Topic ID nơi tin nhắn được gửi (nếu có)"""
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        try:
            return int(thread_id)
        except (ValueError, TypeError):
            pass

    if getattr(message, "is_topic_message", False):
        top_id = getattr(message, "reply_to_top_message_id", None) or getattr(message, "reply_to_message_id", None)
        if top_id is not None:
            try:
                return int(top_id)
            except (ValueError, TypeError):
                pass
    return None


def extract_sync_params(message: Message):
    """
    Phân tích tham số cho lệnh /sync /reup /sync_channel kèm Bộ lọc (Filter) & Chế độ (copy / reup):
    Hỗ trợ:
      - Nguồn: @username, link t.me/..., chat_id, hoặc reply tin nhắn
      - Scope: 'channel' (mặc định), 'comments' (cmt/comment/group/bl), 'all' (kênh + bình luận)
      - Filter thời lượng: >15p, <60p, 15p-45p...
      - Filter từ khóa: naruto, "người nhện", contain:vietsub, kw:marvel, #hanhdong...
      - Filter dung lượng: >100mb, <2gb, size:>500m...
      - Limit: 30, limit:50...
      - Mode: copy hoặc reup
    Trả về: (source_target, limit, sync_filter, is_cancel, show_help, sync_mode, target_scope)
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
        return None, None, None, True, False, "copy", "channel", "tags"

    source_target = None
    limit = None
    sync_filter = SyncFilter()
    sync_mode = "copy"
    target_scope = "channel"
    caption_mode = None  # None nghĩa là dùng cấu hình mặc định trong database ("tags" hoặc "full")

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
            m_link = re.search(r't(?:elegram)?\.me/(?:c/(\d+)|([A-Za-z0-9_]+))', reply_msg.text or reply_msg.caption or "")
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

    # Nếu không có nguồn chỉ định và không reply tin nhắn nguồn -> hiện hướng dẫn
    if not source_target:
        return None, None, None, False, True, sync_mode, target_scope, caption_mode

    return source_target, limit, sync_filter, False, False, sync_mode, target_scope, caption_mode


SYNC_HELP_TEXT = (
    "📖 <b>HƯỚNG DẪN ĐỒNG BỘ PHIM VỀ TOPIC MOVIE:</b>\n"
    "──────────────────────\n"
    "Hỗ trợ sao chép sạch chính chủ (bỏ nhãn Forward) hoặc Re-Upload độc quyền từ Kênh/Group về Topic Movie!\n\n"
    "⚡ <b>Chế độ 1: COPY SIÊU TỐC (Mặc định - Khuyên dùng)</b>\n"
    "• Xóa sạch nhãn 'Đã chuyển tiếp từ', hiển thị 100% do bạn gửi.\n"
    "• Cực nhanh: 1.000 video chỉ mất ~2 phút, 0 MB ổ cứng VPS!\n"
    "• Cú pháp: <code>/sync @ten_kenh &gt;15p</code>\n\n"
    "💾 <b>Chế độ 2: RE-UPLOAD ĐỘC QUYỀN (Tải về VPS ➔ Upload mới)</b>\n"
    "• Tải file về và đăng lại mới hoàn toàn, vượt qua các kênh Chống Copy.\n"
    "• Cú pháp: <code>/reup @ten_kenh 10</code> hoặc <code>/sync @ten_kenh reup &gt;30p 10</code>\n\n"
    "📝 <b>TÙY CHỌN CAPTION / NỘI DUNG TIN NHẮN:</b>\n"
    "• <b>Giữ nguyên bài viết (Full Message):</b> <code>keep_msg</code> hoặc <code>full</code> hoặc <code>giutin</code>\n"
    "  👉 <i>Ví dụ:</i> <code>/sync @ten_kenh full &gt;15p</code> (Giữ trọn nội dung bài viết gốc)\n"
    "• <b>Chỉ lọc giữ Hashtag (#tag):</b> <code>only_tags</code> hoặc <code>tags</code> hoặc <code>chitag</code>\n"
    "  👉 <i>Ví dụ:</i> <code>/sync @ten_kenh tags &gt;15p</code> (Xóa bài gốc, chỉ giữ tag)\n"
    "• 💡 <i>Cài đặt mặc định bằng nút bấm:</i> <code>/sync_caption</code>\n\n"
    "👉 <b>Cách dùng nhanh:</b>\n"
    "1. <b>Reply (Trả lời)</b> 1 tin nhắn đã forward từ kênh đích:\n"
    "   • <code>/sync &gt;15p</code> <i>(Copy phim dài trên 15 phút)</i>\n"
    "   • <code>/sync full &gt;15p</code> <i>(Copy và giữ nguyên vẹn nội dung bài viết)</i>\n"
    "   • <code>/sync vietsub 20</code> <i>(Lấy 20 phim chứa từ khóa 'vietsub')</i>\n"
    "   • <code>/sync \"người nhện\" &gt;30p</code> <i>(Lọc phim chứa cụm từ 'người nhện')</i>\n"
    "   • <code>/reup 10</code> <i>(Tải và reup mới hoàn toàn 10 phim)</i>\n"
    "2. <b>Gõ trực tiếp Link hoặc Username kèm Bộ lọc:</b>\n"
    "   • <code>/sync @ten_kenh full vietsub &gt;15p 30</code>\n"
    "   • <code>/sync @ten_kenh tags &gt;20m 10</code>\n"
    "   • <code>/reup @ten_kenh cmt &gt;10p 10</code> <i>(Quét kho phim trong Nhóm bình luận / Thảo luận liên kết)</i>\n"
    "   • <code>/reup @ten_kenh all &gt;10p 10</code> <i>(Quét cả Kênh chính + Nhóm bình luận)</i>\n"
    "   • <code>/sync https://t.me/c/1234567890/100</code>\n\n"
    "🎯 <b>Các loại bộ lọc:</b>\n"
    "• 🔍 <b>Từ khóa (Contains):</b> <code>vietsub</code>, <code>\"người nhện\"</code>, <code>contain:marvel</code>, <code>#hanhdong</code>\n"
    "• ⏱ <b>Thời lượng:</b> <code>&gt;15p</code>, <code>&gt;1h</code>, <code>&lt;60p</code>, <code>15p-45p</code>\n"
    "• 💬 <b>Phạm vi:</b> <code>cmt</code> <i>(quét bình luận/thảo luận)</i>, <code>all</code> <i>(kênh + bình luận)</i>\n"
    "• 📦 <b>Dung lượng:</b> <code>&gt;100mb</code>, <code>&lt;2gb</code>, <code>size:&gt;500m</code>\n"
    "• 🔢 <b>Giới hạn số lượng:</b> <code>30</code> hoặc <code>limit:30</code>\n"
    "🛑 <i>Dừng tiến trình bất kỳ lúc nào: <code>/sync cancel</code></i>\n"
)
SYNC_VID_HELP_TEXT = SYNC_HELP_TEXT


async def execute_sync_video_process(responder_client: Client, message: Message, fallback_chat_id: int | str = None):
    """Xử lý đồng bộ / forward video từ bất kỳ cuộc trò chuyện nguồn nào về Topic Movie"""
    global SYNC_TASK_STATE

    source_target, limit, sync_filter, is_cancel, show_help, sync_mode, target_scope, caption_mode = extract_sync_params(message)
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

    # Đích đến (Destination): Dùng ở đâu thì lấy đó làm dest (group, supergroup, topic, private)
    target_group_id = message.chat.id
    target_topic_id = get_message_topic_id(message)

    # Nếu nguồn trùng với đích
    if str(source_target) == str(target_group_id) and target_scope != "comments":
        await message.reply_text(
            "⚠️ <b>Kênh/nhóm nguồn trùng với nơi nhận video!</b>\n\n"
            "👉 Hãy chỉ định rõ Kênh/Nhóm nguồn cần lấy video, ví dụ:\n"
            "• <code>/sync @kenh_nguon 20</code>\n"
            "• Hoặc Reply vào 1 tin nhắn đã forward từ kênh nguồn rồi gõ <code>/sync 20</code>"
        )
        return

    # Đảm bảo Userbot có thể resolve và truy cập nhóm đích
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

    limit_desc = f" (Tối đa: <b>{limit} phim</b>)" if limit else " (Toàn bộ kho phim)"
    filter_summary = sync_filter.get_summary() if sync_filter else "Không lọc"
    filter_block = f"\n🔍 <b>Bộ lọc:</b> {filter_summary}" if not sync_filter.is_empty() else ""
    mode_label = "⚡ <b>Copy Siêu Tốc</b> (Chính chủ, không nhãn Forward)" if sync_mode == "copy" else "💾 <b>Re-Upload Độc Quyền</b> (Tải về VPS ➔ Upload mới 100%)"
    cap_label = "📝 Giữ nguyên bài viết" if caption_mode == "full" else "🏷 Chỉ giữ lại Hashtag"

    dest_chat_title = message.chat.title or message.chat.first_name or str(target_group_id)
    dest_name_escaped = html.escape(dest_chat_title)
    if target_topic_id is not None:
        dest_display = f"<b>{dest_name_escaped}</b> (Topic <code>#{target_topic_id}</code>)"
    else:
        dest_display = f"<b>{dest_name_escaped}</b> (<code>{target_group_id}</code>)"

    status_msg = await check_msg.edit_text(
        f"🔄 <b>BẮT ĐẦU ĐỒNG BỘ VIDEO</b>\n"
        f"──────────────────────\n"
        f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b> {source_username} (<code>{actual_source_id}</code>)\n"
        f"🎯 <b>Đích đến:</b> {dest_display}\n"
        f"⚙️ <b>Cơ chế:</b> {mode_label}\n"
        f"📝 <b>Caption:</b> {cap_label}\n"
        f"🔍 <b>Phạm vi:</b> Quét video/phim ({scope_desc}){limit_desc}{filter_block}{linked_info}{mode_notice}\n"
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
            video_items = []
            seen_keys = set()
            for s_id, s_name in sources_to_scan:
                if SYNC_TASK_STATE["cancel"]:
                    break
                async for msg in user.get_chat_history(s_id):
                    if SYNC_TASK_STATE["cancel"]:
                        break
                    scanned_count += 1
                    if is_video_message(msg):
                        if sync_filter.matches(msg):
                            # Khử trùng lặp giữa kênh và nhóm thảo luận
                            f_uid = getattr(msg.video, "file_unique_id", None) or getattr(msg.document, "file_unique_id", None)
                            dedup_key = f_uid if f_uid else (get_message_duration(msg), get_message_file_size(msg))
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)

                            raw_c = msg.caption or msg.text or ""
                            if caption_mode == "full":
                                final_c = raw_c[:2000] if len(raw_c) > 2000 else raw_c
                            else:
                                final_c = extract_tags_only_caption(raw_c)

                            video_items.append({
                                "chat_id": s_id,
                                "id": msg.id,
                                "caption": final_c
                            })
                            if limit and len(video_items) >= limit:
                                break

                    if time.time() - last_update > 3.0:
                        last_update = time.time()
                        limit_str = f"/{limit}" if limit else ""
                        filter_hint = f"\n• 🎯 Bộ lọc: {filter_summary}" if not sync_filter.is_empty() else ""
                        s_str = f" ({s_name})" if len(sources_to_scan) > 1 else ""
                        try:
                            await status_msg.edit_text(
                                f"🔍 <b>Đang quét & lọc video từ:</b> <b>{html.escape(source_title)}</b>{s_str}\n"
                                f"• Đã duyệt: <b>{scanned_count}</b> tin nhắn\n"
                                f"• Khớp bộ lọc: <b>{len(video_items)}{limit_str}</b> video/phim{filter_hint}",
                                reply_markup=InlineKeyboardMarkup([[
                                    InlineKeyboardButton("🛑 Dừng quét", callback_data="cancel_sync_saved")
                                ]])
                            )
                        except Exception:
                            pass
                if limit and len(video_items) >= limit:
                    break

            if SYNC_TASK_STATE["cancel"]:
                await status_msg.edit_text(f"🛑 Đã hủy quét sau khi tìm thấy <b>{len(video_items)}</b> video.")
                return

            if not video_items:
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

            video_items.reverse()
            total_videos = len(video_items)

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
            except Exception as e_res:
                logger.warning(f"[Sync] Userbot resolve peer {target_group_id} chưa thành công: {e_res}. Đang đảm bảo Userbot trong nhóm...")
                await ensure_userbot_in_chat(target_group_id)
                try:
                    to_peer = await user.resolve_peer(target_group_id)
                except Exception:
                    to_peer = await bot.resolve_peer(target_group_id)

            if sync_mode == "copy":
                is_restricted_err = False
                for idx, item in enumerate(video_items, start=1):
                    if SYNC_TASK_STATE["cancel"]:
                        break

                    vid_id = item["id"]
                    vid_chat_id = item["chat_id"]
                    clean_tags = item["caption"]
                    copied_ok = False

                    # Cách 1: Ưu tiên copy_message để vừa xóa nhãn forward vừa áp dụng caption_mode
                    try:
                        target_caption = None if caption_mode == "full" else (clean_tags if clean_tags else "")
                        await user.copy_message(
                            chat_id=target_group_id,
                            from_chat_id=vid_chat_id,
                            message_id=vid_id,
                            caption=target_caption,
                            reply_to_message_id=target_topic_id
                        )
                        forwarded_count += 1
                        copied_ok = True
                    except errors.FloodWait as fw:
                        await asyncio.sleep(fw.value + 1)
                        try:
                            target_caption = None if caption_mode == "full" else (clean_tags if clean_tags else "")
                            await user.copy_message(
                                chat_id=target_group_id,
                                from_chat_id=vid_chat_id,
                                message_id=vid_id,
                                caption=target_caption,
                                reply_to_message_id=target_topic_id
                            )
                            forwarded_count += 1
                            copied_ok = True
                        except Exception as e_retry:
                            logger.error(f"[Sync copy retry error {vid_id}] {e_retry}")
                    except errors.ChatForwardsRestricted:
                        is_restricted_err = True
                        break
                    except Exception as copy_err:
                        # Fallback 1: Thử dùng bot.copy_message nếu có thể
                        try:
                            target_caption = None if caption_mode == "full" else (clean_tags if clean_tags else "")
                            await bot.copy_message(
                                chat_id=target_group_id,
                                from_chat_id=vid_chat_id,
                                message_id=vid_id,
                                caption=target_caption,
                                reply_to_message_id=target_topic_id
                            )
                            forwarded_count += 1
                            copied_ok = True
                        except Exception:
                            # Fallback 2: ForwardMessages qua raw API
                            try:
                                from_peer = await user.resolve_peer(vid_chat_id)
                                drop_cap = (caption_mode == "tags" and not clean_tags)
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
                                if caption_mode == "tags" and clean_tags and hasattr(r, "updates"):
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
                                logger.error(f"[Sync Copy/Forward Error {vid_id}] {fwd_err}")

                    if not copied_ok and not is_restricted_err:
                        error_count += 1

                    now = time.time()
                    if now - last_update > 3.0 or (forwarded_count + error_count) == total_videos:
                        last_update = now
                        pct = int((forwarded_count + error_count) / total_videos * 100)
                        cap_note = "Giữ nguyên bài viết" if caption_mode == "full" else "Chỉ giữ lại tag"
                        try:
                            await status_msg.edit_text(
                                f"⚡ <b>Đang Copy Siêu Tốc sang Topic Movie:</b>\n"
                                f"──────────────────────\n"
                                f"📍 <b>Nguồn:</b> <b>{html.escape(source_title)}</b>\n"
                                f"🎬 <b>Tiến độ:</b> <code>{forwarded_count}/{total_videos}</code> (<b>{pct}%</b>)\n"
                                f"📝 <b>Caption:</b> <i>{cap_note}</i>\n"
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
                        f"⚠️ Nguồn này đã bật <b>Chống sao chép (Restrict Saving Content)</b> nên không thể dùng <code>/sync</code> (Copy Siêu Tốc)!\n\n"
                        f"💡 <b>Giải pháp tối ưu:</b> Hãy dùng lệnh <b><code>/reup</code></b>:\n"
                        f"👉 <code>/reup {source_target} {target_scope if target_scope != 'channel' else ''} ...</code>\n"
                        f"<i>(Hệ thống sẽ tải file gốc về VPS và Re-Upload mới hoàn toàn, vượt 100% cơ chế chống copy của Telegram!)</i>"
                    )
                    return
            else:
                # sync_mode == "reup" (Tải về VPS -> Upload mới hoàn toàn)
                os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
                for idx, item in enumerate(video_items, start=1):
                    if SYNC_TASK_STATE["cancel"]:
                        break

                    vid_id = item["id"]
                    vid_chat_id = item["chat_id"]
                    temp_file = None
                    thumb_file = None
                    try:
                        src_msg = await user.get_messages(vid_chat_id, vid_id)
                        if not src_msg or not is_video_message(src_msg):
                            continue

                        caption = item["caption"]
                        if not caption and caption_mode == "full":
                            caption = src_msg.caption or src_msg.text or ""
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
                        except Exception as upload_err:
                            fallback_done = False
                            if secondary_uploader is not None:
                                try:
                                    await secondary_uploader.send_video(**upload_kwargs)
                                    forwarded_count += 1
                                    fallback_done = True
                                except Exception as se:
                                    if "reply_to_message_id" in upload_kwargs:
                                        upload_kwargs.pop("reply_to_message_id", None)
                                        await secondary_uploader.send_video(**upload_kwargs)
                                        forwarded_count += 1
                                        fallback_done = True
                                    else:
                                        raise se
                            if not fallback_done:
                                if "reply_to_message_id" in upload_kwargs:
                                    upload_kwargs.pop("reply_to_message_id", None)
                                    await uploader.send_video(**upload_kwargs)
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
            linked_tip = ""
            if linked_chat and target_scope == "channel":
                linked_tip = (
                    f"\n\n💬 <b>Gợi ý thêm:</b> Kênh này có Nhóm thảo luận liên kết <b>{html.escape(linked_chat.title or '')}</b> (chứa bình luận & kho phim phụ).\n"
                    f"👉 Để đồng bộ kho phim trong bình luận, dùng: <code>/{'reup' if sync_mode=='reup' else 'sync'} {source_target} cmt ...</code>"
                )

            await status_msg.edit_text(
                f"✅ <b>HOÀN TẤT ĐỒNG BỘ VIDEO!</b>{cancel_note}\n"
                f"──────────────────────\n"
                f"📍 <b>Nguồn quét:</b> <b>{html.escape(source_title)}</b>\n"
                f"⚡ <b>Cơ chế:</b> <b>{mode_lbl}</b>\n"
                f"📝 <b>Caption:</b> <b>{cap_label}</b>\n"
                f"🎬 <b>Tổng video thành công:</b> <code>{forwarded_count}/{total_videos}</code>{filter_note}\n"
                f"⚠️ <b>Thất bại:</b> <code>{error_count}</code>\n"
                f"⏱ <b>Tổng thời gian:</b> <code>{elapsed}s</code>\n"
                f"📂 <b>Đích đến:</b> Supergroup <code>{target_group_id}</code> (Topic #{target_topic_id}){linked_tip}"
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


def get_sync_cap_menu_text_and_markup():
    curr_mode = db.get_setting("sync_caption_mode", "tags")
    mode_text = "📝 Giữ nguyên bài viết (Full Message)" if curr_mode == "full" else "🏷 Chỉ giữ lại Hashtag (Tags Only)"

    text = (
        "⚙️ <b>CÀI ĐẶT CAPTION ĐỒNG BỘ (/sync & /reup)</b>\n"
        "──────────────────────\n"
        "Chọn cách xử lý nội dung văn bản (Caption) kèm video khi sao chép về Topic Movie:\n\n"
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
