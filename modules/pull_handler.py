"""
modules/pull_handler.py - Xử lý lệnh /pull và /pull_json cho ứng dụng MWPlayer và Admin.
Cho phép kéo video/phim từ các nguồn (AVDB, XXVN, MissAV, luồng m3u8/mp4 trực tiếp)
về Telegram Vault hoặc Topic chỉ định trong nhóm Movie Cloud.
"""
import os
import re
import json
import html
import time
import asyncio
import logging
from typing import Dict, Any, Optional, Tuple
from urllib.parse import urlparse

from pyrogram import Client, filters, errors
from pyrogram.types import Message
from pyrogram.enums import ChatType

import config
import db
from modules.core import (
    bot,
    user,
    ALLOWED_GROUP_FILTER,
    CONTROL_CHATS,
    ensure_userbot_in_chat
)
from modules.helpers import is_authorized_admin, auto_delete_message
from modules.jobs import enqueue_download_job
from sniffer import sniff_video_streams

logger = logging.getLogger("MovieBot.Pull")

# Bảng ánh xạ tên tham số linh hoạt sang chuẩn nội bộ
KEY_ALIASES: Dict[str, str] = {
    # URL / Stream
    "url": "url",
    "stream_url": "url",
    "link": "url",
    "video_url": "url",

    # Tiêu đề
    "title": "title",
    "name": "title",
    "movie_name": "title",

    # Referer
    "ref": "referer",
    "referer": "referer",
    "refer": "referer",

    # Origin
    "origin": "origin",
    "orig": "origin",

    # Thumbnail / Poster
    "thumb": "thumbnail",
    "thumbnail": "thumbnail",
    "poster": "thumbnail",
    "img": "thumbnail",
    "poster_url": "thumbnail",

    # Destination Chat
    "dest": "dest",
    "chat": "dest",
    "chat_id": "dest",
    "target_dest": "dest",
    "destination": "dest",

    # Forum Topic / Thread
    "topic": "topic",
    "topic_id": "topic",
    "thread": "topic",
    "thread_id": "topic",
    "target_topic": "topic",

    # Quality
    "q": "quality",
    "quality": "quality",
    "res": "quality",

    # Tags / Hashtags
    "tag": "tags",
    "tags": "tags",
    "hashtag": "tags",

    # Subtitles
    "sub": "sub_url",
    "sub_url": "sub_url",
    "subtitle": "sub_url",

    # Cookies
    "cookie": "cookie",
    "cookies": "cookie",

    # Cắt đoạn
    "start": "trim_start",
    "trim_start": "trim_start",
    "end": "trim_end",
    "trim_end": "trim_end",

    # Nguồn
    "src": "source",
    "source": "source",

    # Audio Mode
    "audio": "is_audio",
    "mp3": "is_audio",
    "is_audio": "is_audio",
    "is_audio_only": "is_audio",
}


def normalize_parsed_data(raw_data: Dict[str, Any]) -> Dict[str, Any]:
    """Chuẩn hóa dictionary đầu vào về dạng chuẩn của MovieBot"""
    data: Dict[str, Any] = {}
    for k, v in raw_data.items():
        if v is None:
            continue
        canon_key = KEY_ALIASES.get(k.lower().strip())
        if canon_key:
            data[canon_key] = v

    # Chuẩn hóa dest (int nếu là số, hoặc str 'me' / '@username')
    if "dest" in data:
        raw_dest = str(data["dest"]).strip()
        try:
            data["dest"] = int(raw_dest)
        except ValueError:
            data["dest"] = raw_dest

    # Chuẩn hóa topic (int nếu là số)
    if "topic" in data:
        raw_topic = str(data["topic"]).strip()
        if raw_topic.lower() in ("", "none", "null", "0"):
            data["topic"] = None
        else:
            try:
                data["topic"] = int(raw_topic)
            except ValueError:
                data["topic"] = None

    # Chuẩn hóa is_audio
    if "is_audio" in data:
        val = data["is_audio"]
        if isinstance(val, bool):
            data["is_audio"] = val
        else:
            data["is_audio"] = str(val).lower() in ("true", "1", "yes", "mp3", "audio")

    # Chuẩn hóa quality
    if "quality" in data and data["quality"]:
        q_str = str(data["quality"]).lower().strip().rstrip("p")
        data["quality"] = q_str

    return data


def parse_pull_command(text: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Phân tích câu lệnh /pull hoặc /pull_json.
    Hỗ trợ 2 kiểu:
    1. JSON structured: /pull_json { "url": "...", "title": "..." }
    2. Key-Value CLI: /pull <url> title="..." ref="..." dest="..." topic="..." tag="..."
    """
    if not text:
        return None, "EMPTY"

    # Nếu có tiền tố [MWPlayer], bóc tách lấy phần command chính
    match_cmd = re.search(r'(/(?:pull_json|pull_stream|pull)\b[\s\S]*)', text, re.IGNORECASE)
    if match_cmd:
        text = match_cmd.group(1).strip()

    # Bỏ lệnh /pull hoặc /pull_json ban đầu để lấy nội dung
    payload = re.sub(r'^/(?:pull_json|pull_stream|pull)(?:@\w+)?\s*', '', text, flags=re.IGNORECASE).strip()
    if not payload:
        return None, "EMPTY"

    # 1. Kiểm tra nếu payload là JSON (bắt đầu bằng { hoặc có block ```json ... ```)
    json_match = re.search(r'(\{[\s\S]*\})', payload)
    if json_match:
        raw_json_str = json_match.group(1).strip()
        try:
            parsed_json = json.loads(raw_json_str)
            if isinstance(parsed_json, dict):
                norm_data = normalize_parsed_data(parsed_json)
                if not norm_data.get("url"):
                    return None, "Thiếu trường 'url' hoặc 'stream_url' trong JSON."
                return norm_data, None
        except Exception as e:
            # Nếu có vẻ người dùng cố tình gửi JSON nhưng sai cú pháp
            if payload.startswith("{") or "```json" in payload:
                return None, f"Lỗi cú pháp JSON: {e}"

    # 2. Phân tích kiểu Key-Value (CLI style)
    # QUAN TRỌNG: Phải bóc tách URL ra trước để tránh việc query parameters trong URL
    # (như ?e=123&name=upload18&d=apple) bị regex key=value bắt nhầm và cắt mất query string!
    raw_kv: Dict[str, Any] = {}
    extracted_url = None

    # 2.1. Kiểm tra cờ URL tường minh (url=..., stream_url=..., link=..., video_url=...)
    url_flag_m = re.search(r'\b(?:url|stream_url|link|video_url)=(?:"([^"]*)"|\'([^\']*)\'|(\S+))', payload, re.IGNORECASE)
    if url_flag_m:
        extracted_url = url_flag_m.group(1) or url_flag_m.group(2) or url_flag_m.group(3)
        # Xóa cờ URL ra khỏi payload trước khi phân tích các cờ khác
        payload = payload[:url_flag_m.start()] + ' ' + payload[url_flag_m.end():]
    else:
        # 2.2. Tìm URL trần đầu tiên (https?://...)
        bare_url_m = re.search(r'(https?://[^\s"\'>]+)', payload)
        if bare_url_m:
            extracted_url = bare_url_m.group(1)
            # Xóa URL ra khỏi payload
            payload = payload[:bare_url_m.start()] + ' ' + payload[bare_url_m.end():]

    if extracted_url:
        raw_kv["url"] = extracted_url.strip()

    # 2.3. Quét các tham số key=value còn lại (title="...", ref="...", dest="...", topic="...", etc.)
    kv_pattern = re.compile(r'(\b[a-zA-Z_][a-zA-Z0-9_]*)=(?:"([^"]*)"|\'([^\']*)\'|(\S+))')
    for m in kv_pattern.finditer(payload):
        k = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        raw_kv[k] = val

    # 2.4. Loại bỏ các cặp key=value ra khỏi payload để lấy phần title còn dư (nếu người dùng viết /pull <url> Tên Phim)
    remainder = kv_pattern.sub(' ', payload).strip()
    if remainder and "title" not in raw_kv:
        # Lọc bỏ dấu ngoặc nhọn thừa nếu có
        clean_rem = remainder.strip(' "\'{}')
        if clean_rem:
            raw_kv["title"] = clean_rem

    norm_data = normalize_parsed_data(raw_kv)
    if not norm_data.get("url"):
        return None, "Thiếu URL video hoặc stream."

    return norm_data, None


def is_direct_stream(url: str) -> bool:
    """Kiểm tra xem URL có phải là luồng stream/media trực tiếp (m3u8, mp4, ts...) hay không"""
    if not url:
        return False
    u = url.lower()
    clean_u = u.split("?")[0]
    stream_exts = (".m3u8", ".mp4", ".mkv", ".webm", ".ts", ".m4v", ".mp3", ".m4a")
    if any(clean_u.endswith(ext) for ext in stream_exts):
        return True
    if any(k in u for k in [".m3u8", "/hls/", "manifest", "helvid.com/m/", "upload18", "/s/", "/v/"]):
        return True
    return False


async def execute_pull_request(data: Dict[str, Any], client: Client = bot, message: Message = None) -> Dict[str, Any]:
    """
    Thực thi tạo tác vụ kéo phim từ dictionary thông tin đã chuẩn hóa.
    Được gọi bởi:
    1. Handler lệnh Telegram /pull, /pull_json
    2. API Server endpoint POST /api/pull
    """
    url = data.get("url", "").strip()
    if not url:
        return {"success": False, "error": "Thiếu URL luồng video hoặc trang web."}

    parsed_u = urlparse(url)
    domain_lower = (parsed_u.netloc or "").lower()

    # Tự động giải mã nếu path là base64 của Surrit/Sixst (/v/...) - trừ Helvid vì Helvid yêu cầu giữ nguyên /m/L3Yv...
    path_stripped = (parsed_u.path or "").strip("/")
    if "helvid" not in domain_lower and (path_stripped.startswith("L3Yv") or "/L3Yv" in url):
        try:
            import base64
            b64_candidate = path_stripped
            if "/" in b64_candidate:
                parts = b64_candidate.split("/")
                for p in parts:
                    if p.startswith("L3Yv"):
                        b64_candidate = p
                        break
            if b64_candidate.startswith("L3Yv"):
                pad = len(b64_candidate) % 4
                if pad:
                    b64_candidate += "=" * (4 - pad)
                decoded_path = base64.b64decode(b64_candidate).decode("utf-8", errors="ignore")
                if decoded_path.startswith("/v/"):
                    url = f"{parsed_u.scheme}://{parsed_u.netloc}{decoded_path}"
                    if parsed_u.query:
                        url += f"?{parsed_u.query}"
                    parsed_u = urlparse(url)
                    domain_lower = (parsed_u.netloc or "").lower()
                    logger.info(f"[Pull] Đã giải mã path base64 Surrit thành: {url}")
        except Exception as e_b64:
            logger.debug(f"[Pull] Không thể giải mã base64 path: {e_b64}")

    title = data.get("title", "").strip()
    referer = data.get("referer", "").strip()
    origin = data.get("origin", "").strip()
    thumbnail = data.get("thumbnail", "").strip()
    dest = data.get("dest")
    topic = data.get("topic")
    quality = data.get("quality")
    tags = data.get("tags")
    sub_url = data.get("sub_url")
    cookie = data.get("cookie")
    trim_start = data.get("trim_start")
    trim_end = data.get("trim_end")
    source = data.get("source", "").strip()
    is_audio = bool(data.get("is_audio", False))

    logger.info(f"[Pull] Nhận lệnh kéo phim: URL={url}, Title='{title}', Referer='{referer}', Dest={dest}, Topic={topic}")

    # Tự động suy luận referer / origin / source theo domain nếu thiếu
    if not referer:
        if any(k in domain_lower for k in ["missav", "surrit", "sixst"]):
            referer = "https://missav.ai/"
        elif any(k in domain_lower for k in ["helvid", "upload18"]):
            referer = "https://upload18.org/"
        elif "xxvn" in domain_lower:
            referer = f"{parsed_u.scheme}://{parsed_u.netloc}/"
        elif "avdb" in domain_lower:
            referer = "https://avdb.tv/"
        else:
            referer = f"{parsed_u.scheme}://{parsed_u.netloc}/" if parsed_u.netloc else ""

    if not origin and referer:
        p_ref = urlparse(referer)
        origin = f"{p_ref.scheme}://{p_ref.netloc}"

    if not source:
        if any(k in domain_lower or k in (referer or "") for k in ["missav", "surrit", "sixst"]):
            source = "missav"
        elif any(k in domain_lower or k in (referer or "") for k in ["helvid", "upload18"]):
            source = "missav"
        elif "xxvn" in domain_lower or "xxvn" in (referer or ""):
            source = "xxvn"
        elif "avdb" in domain_lower or "avdb" in (referer or ""):
            source = "avdb"
        else:
            source = "mwplayer"

    # Xử lý trường hợp URL là trang web cần dò luồng (sniff)
    stream_url = url
    if not is_direct_stream(url):
        logger.info(f"[Pull] URL {url} là trang web, đang thực hiện dò luồng stream tự động...")
        if message:
            try:
                await message.reply_text("🔍 <b>Đang phân tích trang web và bóc tách luồng video...</b>")
            except Exception:
                pass

        try:
            sniff_res = await sniff_video_streams(url, timeout_sec=15)
            if sniff_res and sniff_res.get("streams"):
                streams = sniff_res["streams"]
                chosen_stream = None
                if quality:
                    q_target = f"{quality}p" if not quality.endswith("p") else quality
                    for s in streams:
                        if q_target in (s.get("qualities") or []):
                            chosen_stream = s
                            break
                if not chosen_stream:
                    chosen_stream = streams[0]

                stream_url = chosen_stream.get("url") or url
                if not title and sniff_res.get("title"):
                    title = sniff_res["title"]
                if not thumbnail and sniff_res.get("thumbnail"):
                    thumbnail = sniff_res["thumbnail"]
                if not referer and chosen_stream.get("referer"):
                    referer = chosen_stream["referer"]
                    p_ref = urlparse(referer)
                    origin = f"{p_ref.scheme}://{p_ref.netloc}"
        except Exception as e_sniff:
            logger.warning(f"[Pull] Quá trình dò luồng thất bại, fallback sang tải trực tiếp URL: {e_sniff}")
            stream_url = url

    if not title:
        title = f"{source.upper()} Video" if source else "Video"

    # Lấy đích lưu trữ mặc định nếu chưa chỉ định
    vault_topics = db.get_topic_destinations()
    if dest is None:
        dest = vault_topics.get("movie_group_id") or vault_topics.get("group_id") or db.get_upload_destination() or "me"

    if topic is None and not is_audio:
        raw_topic_movie = vault_topics.get("topic_movie")
        if raw_topic_movie:
            try:
                topic = int(raw_topic_movie)
            except ValueError:
                topic = None

    # Đảm bảo Userbot có quyền trong nhóm lưu trữ nếu cần
    if str(dest).lower() != "me":
        try:
            await ensure_userbot_in_chat(dest)
        except Exception as e_chat:
            logger.debug(f"[Pull] ensure_userbot_in_chat({dest}): {e_chat}")

    # Đóng gói cấu hình tác vụ
    selected = {
        "url": stream_url,
        "referer": referer,
        "origin": origin,
        "cookie": cookie or "",
        "dest": dest,
        "topic": topic,
        "tags": tags,
        "sub_url": sub_url,
        "qualities": [quality] if quality else ["1080"],
        "source": source
    }

    task = {
        "title": title,
        "page_url": url,
        "thumbnail": thumbnail,
        "crawler_meta": {
            "dest": dest,
            "topic": topic,
            "tags": tags,
            "source": source
        }
    }

    # Đưa vào hàng đợi xử lý Pipeline
    job = await enqueue_download_job(
        client=client,
        message=message,
        task=task,
        selected=selected,
        idx=0,
        quality=quality,
        is_audio_only=is_audio,
        trim_start=trim_start,
        trim_end=trim_end,
        reuse_message=False,
        silent=False
    )

    job_id = job.job_id if job else None
    return {
        "success": True,
        "job_id": job_id,
        "title": title,
        "stream_url": stream_url,
        "dest": dest,
        "topic": topic,
        "source": source,
        "quality": quality
    }


HELP_PULL_TEXT = (
    "🌐 <b>KÉO PHIM TỪ XA CHO MWPLAYER & ADMIN (/pull, /pull_json)</b>\n"
    "──────────────────────\n"
    "Hỗ trợ kéo phim trực tiếp từ các nguồn (AVDB, XXVN, MissAV, luồng m3u8, mp4...) "
    "về kênh/nhóm hoặc Topic Telegram chỉ định.\n\n"
    "👉 <b>Định dạng 1 — Lệnh ngắn (Key-Value):</b>\n"
    "<code>/pull &lt;url&gt; title=\"...\" ref=\"...\" thumb=\"...\" dest=\"...\" topic=\"...\" tag=\"...\"</code>\n\n"
    "• <b>Ví dụ kéo luồng m3u8:</b>\n"
    "<code>/pull https://domain.com/video.m3u8 title=\"SSIS-123 Cô Giáo Thảo\" ref=\"https://missav.ai/\" "
    "dest=\"-1004495574377\" topic=\"317\" tag=\"xxvn, jav\"</code>\n\n"
    "👉 <b>Định dạng 2 — Cấu trúc JSON (/pull_json):</b>\n"
    "<pre><code>/pull_json {\n"
    "  \"url\": \"https://domain.com/video.m3u8\",\n"
    "  \"title\": \"SSIS-123 Cô Giáo Thảo\",\n"
    "  \"referer\": \"https://missav.ai/\",\n"
    "  \"thumbnail\": \"https://domain.com/poster.jpg\",\n"
    "  \"dest\": -1004495574377,\n"
    "  \"topic\": 317,\n"
    "  \"quality\": \"1080\",\n"
    "  \"tags\": [\"xxvn\", \"jav\"],\n"
    "  \"source\": \"missav\"\n"
    "}</code></pre>\n"
    "👉 <b>Định dạng 3 — Tự động dò luồng trang web:</b>\n"
    "<code>/pull https://missav.ai/dm123/ssis-123</code> (Bot tự động bóc tách luồng m3u8 và tải)\n\n"
    "💡 <i>Chỉ tài khoản Admin MovieBot hoặc Userbot mới có quyền kích hoạt lệnh này.</i>"
)


@bot.on_message(filters.command(["pull", "pull_json", "pull_stream"], prefixes=["/", ".", "!"]))
async def bot_cmd_pull(client: Client, message: Message):
    """Handler nhận lệnh kéo phim qua Bot client"""
    sender_id = message.from_user.id if message.from_user else None

    # Kiểm tra quyền Admin
    if sender_id:
        if not is_authorized_admin(sender_id):
            ans = await message.reply_text("⛔ <b>Bạn không có quyền thực hiện lệnh này.</b> (Yêu cầu Admin MovieBot)")
            asyncio.create_task(auto_delete_message(ans, delay_seconds=15))
            return
    else:
        chat_id = message.sender_chat.id if message.sender_chat else message.chat.id
        if chat_id not in CONTROL_CHATS and not is_authorized_admin(chat_id):
            ans = await message.reply_text("⛔ <b>Bạn không có quyền thực hiện lệnh này.</b> (Yêu cầu Admin MovieBot)")
            asyncio.create_task(auto_delete_message(ans, delay_seconds=15))
            return

    raw_text = message.text or ""
    parsed_data, err = parse_pull_command(raw_text)

    if err == "EMPTY":
        await message.reply_text(HELP_PULL_TEXT)
        return
    elif err:
        await message.reply_text(f"⚠️ <b>Lỗi tham số kéo phim:</b> {html.escape(err)}\n\n{HELP_PULL_TEXT}")
        return

    try:
        res = await execute_pull_request(parsed_data, client=client, message=message)
        if not res.get("success"):
            await message.reply_text(f"❌ <b>Kéo phim thất bại:</b> {html.escape(res.get('error', 'Không xác định'))}")
            return

        dest_val = res.get("dest")
        topic_val = res.get("topic")
        dest_str = "Saved Messages" if str(dest_val).lower() == "me" else f"Chat <code>{dest_val}</code>"
        if topic_val:
            dest_str = f"{dest_str} (Topic #<code>{topic_val}</code>)"

        q_info = f" | <b>Chất lượng:</b> <code>{res.get('quality')}p</code>" if res.get('quality') else ""
        await message.reply_text(
            f"🚀 <b>[MWPlayer] Đã kích hoạt kéo phim thành công!</b>\n"
            f"──────────────────────\n"
            f"🎬 <b>Tiêu đề:</b> <code>{html.escape(res.get('title', 'Video'))}</code>\n"
            f"🌐 <b>Nguồn:</b> <code>{html.escape(res.get('source', 'stream'))}</code>{q_info}\n"
            f"🎯 <b>Nơi lưu:</b> {dest_str}\n"
            f"⏳ <i>Tác vụ [Job #{res.get('job_id')}] đã được đưa vào hàng đợi tải xuống!</i>"
        )
    except Exception as e:
        logger.error(f"[Pull] Lỗi bot_cmd_pull: {e}", exc_info=True)
        await message.reply_text(f"❌ <b>Lỗi hệ thống khi kích hoạt kéo phim:</b> {html.escape(str(e))}")


@user.on_message((filters.me | filters.outgoing) & filters.command(["pull", "pull_json", "pull_stream"], prefixes=["/", "."]))
async def user_cmd_pull(client: Client, message: Message):
    """Handler nhận lệnh kéo phim do tài khoản Admin/Userbot tự gửi"""
    raw_text = message.text or ""
    # Nếu gửi trong CONTROL_CHATS mà bắt đầu bằng '/', bot client sẽ xử lý để tránh chạy 2 lần
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return

    parsed_data, err = parse_pull_command(raw_text)
    if err == "EMPTY":
        await message.reply_text(HELP_PULL_TEXT)
        return
    elif err:
        await message.reply_text(f"⚠️ <b>Lỗi tham số kéo phim:</b> {html.escape(err)}")
        return

    try:
        res = await execute_pull_request(parsed_data, client=client, message=message)
        if not res.get("success"):
            await message.reply_text(f"❌ <b>Kéo phim thất bại:</b> {html.escape(res.get('error', 'Không xác định'))}")
            return

        dest_val = res.get("dest")
        topic_val = res.get("topic")
        dest_str = "Saved Messages" if str(dest_val).lower() == "me" else f"Chat <code>{dest_val}</code>"
        if topic_val:
            dest_str = f"{dest_str} (Topic #<code>{topic_val}</code>)"

        await message.reply_text(
            f"🚀 <b>[MWPlayer Userbot] Đã kích hoạt kéo phim thành công!</b>\n"
            f"──────────────────────\n"
            f"🎬 <b>Tiêu đề:</b> <code>{html.escape(res.get('title', 'Video'))}</code>\n"
            f"🎯 <b>Nơi lưu:</b> {dest_str}\n"
            f"⏳ <i>Tác vụ [Job #{res.get('job_id')}] đã bắt đầu tải!</i>"
        )
    except Exception as e:
        logger.error(f"[Pull] Lỗi user_cmd_pull: {e}", exc_info=True)
        await message.reply_text(f"❌ <b>Lỗi khi kéo phim:</b> {html.escape(str(e))}")
