import re
import asyncio
from pyrogram import Client, filters, ContinuePropagation
from pyrogram.types import Message

from downloader import format_time, parse_time_to_seconds
from modules.core import (
    bot,
    ALLOWED_GROUP_FILTER,
    MAX_CONCURRENT_DOWNLOADS,
    SNIFFED_TASKS,
    SNIFFED_TASKS_BY_MSG
)
from modules.jobs import enqueue_download_job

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
    """
    clean_text = text.strip() if text else ""
    clean_text = re.sub(r"^[/.!]cut(?:@\w+)?\s*", "", clean_text, flags=re.IGNORECASE).strip()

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
        if s_i < total_segs:
            await asyncio.sleep(0.5)


def _is_sniffed_task_reply(_, __, message: Message) -> bool:
    """Chỉ kích hoạt handler này nếu tin nhắn reply trỏ đúng vào thẻ video sniffed card"""
    if not message or not message.reply_to_message:
        return False
    return message.reply_to_message.id in SNIFFED_TASKS_BY_MSG

sniff_task_reply_filter = filters.create(_is_sniffed_task_reply)

@bot.on_message(ALLOWED_GROUP_FILTER & sniff_task_reply_filter)
async def handle_time_range_reply(client: Client, message: Message):
    if not message.reply_to_message or message.reply_to_message.id not in SNIFFED_TASKS_BY_MSG:
        raise ContinuePropagation

    raw_text = (message.text or "").strip()
    if not raw_text:
        raise ContinuePropagation

    task = SNIFFED_TASKS_BY_MSG[message.reply_to_message.id]
    streams = task.get("streams", [])
    if not streams:
        raise ContinuePropagation

    idx, segments, quality, is_audio_only, err = parse_multi_cut_parameters(raw_text, len(streams))
    if err:
        raise ContinuePropagation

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
        if s_i < total_segs:
            await asyncio.sleep(0.5)

