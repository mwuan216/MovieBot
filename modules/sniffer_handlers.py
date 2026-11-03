import re
import html
import time
import asyncio
from urllib.parse import urlparse
from pyrogram import Client, filters, errors
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

import db
from sniffer import sniff_video_streams
from downloader import format_time
from modules.core import (
    bot,
    logger,
    ALLOWED_GROUP_FILTER,
    ALL_JOBS,
    SNIFFED_TASKS,
    SNIFFED_TASKS_BY_MSG
)
from modules.helpers import (
    auto_delete_message,
    safe_edit_or_reply,
    generate_cut_presets,
    build_sniff_text_and_markup
)
from modules.jobs import (
    cancel_specific_job,
    stop_or_cancel_all,
    send_queue_status,
    enqueue_download_job
)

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
                status = await safe_edit_or_reply(status, analyzing_text, delete_old_on_new=False)
            else:
                try:
                    status = await message.reply_text(analyzing_text)
                except errors.FloodWait as fw:
                    await asyncio.sleep(fw.value + 1)
                    try:
                        status = await message.reply_text(analyzing_text)
                    except Exception:
                        status = None
                except Exception as e:
                    logger.error(f"Lỗi gửi tin nhắn sniff: {e}")
                    status = None

            if not status:
                return

            try:
                result = await asyncio.wait_for(sniff_video_streams(page_url, timeout_sec=20), timeout=30.0)
            except asyncio.TimeoutError:
                logger.warning(f"Timeout khi quét link: {page_url}")
                fail_msg = await safe_edit_or_reply(
                    status,
                    "⏱ <b>Thời gian phân tích link vượt quá giới hạn (30s).</b>\n"
                    "💡 Trang web phản hồi quá chậm hoặc chặn bot quét luồng.\n\n"
                    "🗑 <i>Thông báo này sẽ tự động xóa sau 20 giây.</i>",
                    delete_old_on_new=False
                )
                asyncio.create_task(auto_delete_message(fail_msg or status, delay_seconds=20))
                return
            except Exception as e:
                logger.error(f"Lỗi khi quét link {page_url}: {e}")
                fail_msg = await safe_edit_or_reply(
                    status,
                    f"❌ <b>Lỗi khi phân tích luồng:</b>\n<code>{html.escape(str(e)[:250])}</code>\n\n"
                    "🗑 <i>Thông báo này sẽ tự động xóa sau 20 giây.</i>",
                    delete_old_on_new=False
                )
                asyncio.create_task(auto_delete_message(fail_msg or status, delay_seconds=20))
                return

            streams = result.get("streams", []) if isinstance(result, dict) else result
            title = result.get("title", "Video") if isinstance(result, dict) else "Video"
            duration = result.get("duration", 0) if isinstance(result, dict) else 0
            file_size = result.get("file_size", 0) if isinstance(result, dict) else 0

            if not streams:
                if current_mode == "mp3":
                    fail_text = (
                        "❌ <b>Không tìm thấy nguồn âm thanh / video nào để tách MP3.</b>\n"
                        "💡 Vui lòng kiểm tra lại link hoặc trang có yêu cầu đăng nhập/CAPTCHA.\n\n"
                        "🗑 <i>Thông báo này sẽ tự động xóa sau 30 giây.</i>"
                    )
                else:
                    fail_text = (
                        "❌ <b>Không tìm thấy luồng phát video khả dụng nào.</b>\n"
                        "💡 Vui lòng kiểm tra lại link hoặc trang có yêu cầu đăng nhập/CAPTCHA.\n\n"
                        "🗑 <i>Thông báo này sẽ tự động xóa sau 30 giây.</i>"
                    )
                fail_msg = await safe_edit_or_reply(status, fail_text, delete_old_on_new=False)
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

            text, markup = build_sniff_text_and_markup(task_data)
            final_msg = await safe_edit_or_reply(status, text, reply_markup=markup, chat_id=chat_id, delete_old_on_new=True)
            active_id = final_msg.id if final_msg else status.id
            SNIFFED_TASKS_BY_MSG[active_id] = task_data
            if status and status.id != active_id:
                SNIFFED_TASKS_BY_MSG[status.id] = task_data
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


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^/(?:dl|get)_(\d+)(?:_([a-zA-Z0-9]+))?(?:@\w+)?(?:\s|$)"))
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

    match = re.match(r"^/(?:dl|get)_(\d+)(?:_([a-zA-Z0-9]+))?(?:@\w+)?", message.text)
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


# ==================== CALLBACK QUERY HANDLERS ====================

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
        await show_cut_time_menu(query, task, idx, quality="mp3")
        return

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

