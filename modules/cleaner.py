"""
MovieBot - Message Cleaner & Source Purifier Module
Handles:
1. Message Purging (/del, /delete, /purge) with type/duration/count filters
2. Source Purification (/clean_source, /purify) for in-place re-forwarding with tag extraction
"""
import re
import time
import asyncio
import logging
from pyrogram import Client, filters, raw, errors
from pyrogram.types import Message

import db
from modules.core import bot, user, CONTROL_CHATS
from modules.helpers import auto_delete_message, is_authorized_admin
from modules.utils import parse_time_to_seconds
from modules.filters import (
    get_message_duration,
    get_message_topic_id,
    is_video_message,
    extract_tags_only_caption,
)

logger = logging.getLogger("MovieBot.Cleaner")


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
    - /del fwd all           -> tất cả video dính forward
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
    - Loại: vid/text/photo/audio/media/bot/fwd
    - Thời lượng: <10p, >30m, <=15p...
    - Số lượng: [N] (hỗ trợ xóa hàng nghìn tin) hoặc all
    - Tự động nhận diện và quét chuẩn xác trong Forum Topic hoặc toàn bộ Chat
    """
    text = (message.text or "").strip()
    msg_type, dur_op, dur_sec, dur_raw, count = parse_del_args(text)

    if isinstance(count, int) and count <= 0:
        await message.reply_text("⚠️ Số lượng tin nhắn cần xóa phải lớn hơn 0.")
        return

    chat_id = message.chat.id
    topic_id = get_message_topic_id(message)

    is_delete_all = (count == "all")
    target_count = 5000 if is_delete_all else int(count)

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
    count_label = "Tất cả (tối đa 5000)" if is_delete_all else f"Tối đa {target_count} tin"
    filter_descs.append(f"Số lượng: <code>{count_label}</code>")
    filter_info = " | ".join(filter_descs)

    status_msg = await message.reply_text(f"⏳ Đang quét và lọc tin nhắn ({filter_info})...")

    # Giới hạn quét lịch sử: mở rộng tối đa để gom đủ số lượng tin yêu cầu
    scan_limit = min(20000, max(target_count * 4, 3000)) if not is_delete_all else 8000
    trigger_msg_id = message.id
    status_msg_id = status_msg.id
    matching_msg_ids = []

    # 1. Quét tin nhắn: Nếu đang ở trong một Forum Topic, ưu tiên get_discussion_replies
    # để lấy trực tiếp toàn bộ tin nhắn thuộc đúng topic đó mà không bị tin nhắn topic khác làm nghẽn
    used_topic_replies = False
    if topic_id is not None:
        try:
            async for m in user.get_discussion_replies(chat_id, topic_id, limit=scan_limit):
                if m.id in (trigger_msg_id, status_msg_id):
                    continue
                if check_message_matches(m, msg_type, dur_op, dur_sec, topic_id=topic_id):
                    matching_msg_ids.append(m.id)
                    if not is_delete_all and len(matching_msg_ids) >= target_count:
                        break
            used_topic_replies = True
        except Exception as e_disc:
            logger.warning(f"[Del] get_discussion_replies không khả dụng: {e_disc}. Chuyển sang get_chat_history...")

    # 2. Quét bằng get_chat_history (nếu không dùng được topic replies hoặc chat không chia topic)
    if not used_topic_replies:
        try:
            async for m in user.get_chat_history(chat_id, limit=scan_limit):
                if m.id in (trigger_msg_id, status_msg_id):
                    continue
                if check_message_matches(m, msg_type, dur_op, dur_sec, topic_id=topic_id):
                    matching_msg_ids.append(m.id)
                    if not is_delete_all and len(matching_msg_ids) >= target_count:
                        break
        except Exception as e_hist:
            logger.error(f"[Del] Lỗi get_chat_history: {e_hist}")
            try:
                await status_msg.edit_text(f"❌ Không thể đọc lịch sử tin nhắn: {e_hist}")
            except Exception:
                pass
            return

    # Nếu người dùng reply trực tiếp vào 1 tin nhắn và dùng /del (không có bộ lọc phức tạp)
    if not msg_type and not dur_sec and count == 1 and message.reply_to_message:
        replied_id = message.reply_to_message.id
        if replied_id not in (status_msg_id, trigger_msg_id) and replied_id not in matching_msg_ids:
            matching_msg_ids.insert(0, replied_id)

    if not matching_msg_ids:
        try:
            final_msg = await status_msg.edit_text(f"ℹ️ Không tìm thấy tin nhắn nào thỏa mãn bộ lọc:\n{filter_info}")
            asyncio.create_task(auto_delete_message(final_msg, delay_seconds=6))
        except Exception:
            pass
        try:
            await message.delete()
        except Exception:
            pass
        return

    # Gom các tin nhắn cần xóa (bảo đảm không xóa nhầm status_msg trước khi hoàn tất)
    all_to_delete = [mid for mid in matching_msg_ids if mid not in (status_msg_id, trigger_msg_id)]
    all_to_delete.append(trigger_msg_id)

    try:
        await status_msg.edit_text(f"🗑 Đã tìm thấy {len(matching_msg_ids)} tin nhắn thỏa mãn. Đang tiến hành xóa...")
    except Exception:
        pass

    deleted_total = 0
    chunk_size = 100
    for i in range(0, len(all_to_delete), chunk_size):
        chunk = all_to_delete[i:i + chunk_size]
        success = False
        try:
            res = await user.delete_messages(chat_id=chat_id, message_ids=chunk)
            num = res if isinstance(res, int) and res > 0 else len([mid for mid in chunk if mid in matching_msg_ids])
            deleted_total += num
            success = True
        except Exception as e:
            logger.warning(f"[Del] user.delete_messages thất bại: {e}")

        if not success:
            try:
                res = await client.delete_messages(chat_id=chat_id, message_ids=chunk)
                num = res if isinstance(res, int) and res > 0 else len([mid for mid in chunk if mid in matching_msg_ids])
                deleted_total += num
            except Exception as e:
                logger.error(f"[Del] client.delete_messages thất bại: {e}")

        await asyncio.sleep(0.15)

    final_text = (
        f"🗑 <b>Đã xóa thành công {deleted_total} tin nhắn!</b>\n"
        f"🔍 <b>Bộ lọc:</b> {filter_info}"
    )
    try:
        final_msg = await status_msg.edit_text(final_text)
        asyncio.create_task(auto_delete_message(final_msg, delay_seconds=8))
    except Exception:
        try:
            final_msg = await message.reply_text(final_text)
            asyncio.create_task(auto_delete_message(final_msg, delay_seconds=8))
        except Exception:
            pass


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
        from modules.core import ensure_userbot_in_chat
        await ensure_userbot_in_chat(dest_group_id)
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


# Handlers for /del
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


# Handlers for /clean_source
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
