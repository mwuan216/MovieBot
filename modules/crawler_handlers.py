import html
import time
import asyncio
import logging
import re
from typing import List, Dict, Any, Optional
from urllib.parse import quote, unquote

from pyrogram import Client, filters, errors
from pyrogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)

import db
from modules.core import bot, user, ALLOWED_GROUP_FILTER, CONTROL_CHATS, get_max_concurrent_downloads
from modules.helpers import auto_delete_message, build_reply_keyboard, build_inline_menu_markup
from modules.jobs import enqueue_download_job
from modules.crawler import (
    crawler,
    SOURCE_LABELS,
    CATEGORIES,
    COUNTRIES,
    YEARS,
    GENRES
)

logger = logging.getLogger("MovieBot.Crawler")

# Bộ nhớ đệm lưu danh sách phim trước đó để nút "Quay lại" phục hồi lại giao diện
CRAWLER_BACK_CACHE: Dict[Any, Dict[str, Any]] = {}
MOVIE_RANGE_WAITING: Dict[Any, Dict[str, Any]] = {}
ACTIVE_BATCH_PULL: Dict[str, Any] = {"running": False, "cancel": False, "task": None, "msg": None}
WAITING_SEARCH_CHATS: Dict[int, float] = {}


def save_crawler_back_state(chat_id: int, msg_id: int, text: str, markup: Any):
    """Lưu lại trạng thái danh sách tìm kiếm/phim mới để nút Back quay lại đúng bước trước"""
    now = time.time()
    if len(CRAWLER_BACK_CACHE) > 200:
        expired_keys = [k for k, v in CRAWLER_BACK_CACHE.items() if now - v.get("updated_at", 0) > 7200]
        for k in expired_keys:
            CRAWLER_BACK_CACHE.pop(k, None)
        if len(CRAWLER_BACK_CACHE) > 200:
            sorted_keys = sorted(CRAWLER_BACK_CACHE.keys(), key=lambda k: CRAWLER_BACK_CACHE[k].get("updated_at", 0))
            for k in sorted_keys[:50]:
                CRAWLER_BACK_CACHE.pop(k, None)

    CRAWLER_BACK_CACHE[(chat_id, msg_id)] = {
        "text": text,
        "markup": markup,
        "updated_at": now
    }


def normalize_quality(raw_q: str) -> str:
    """Chuẩn hóa chuỗi chất lượng từ API thành số độ phân giải pixel chuẩn (1080, 720...)"""
    if not raw_q:
        return "1080"
    q = str(raw_q).lower().strip()
    if "4k" in q or "2160" in q:
        return "2160"
    if "2k" in q or "1440" in q:
        return "1440"
    if "fhd" in q or "1080" in q:
        return "1080"
    if "hd" in q or "720" in q:
        return "720"
    if "480" in q or "sd" in q:
        return "480"
    if "360" in q:
        return "360"
    return "1080"


def parse_episode_range(range_str: str, max_ep: int = 9999, remaining_nums: list = None) -> list:
    """Chuyển chuỗi khoảng tập (vd '17-40', '1..10', '17 40', '5,7,9-12', 'all', 'remaining') thành danh sách tập int"""
    if not range_str:
        return []
    s = range_str.strip().lower()
    if s in ("all", "full", "tatca"):
        return list(range(1, max_ep + 1))
    if s in ("remaining", "conlai", "tieptheo", "rem"):
        if remaining_nums:
            return sorted(remaining_nums)
        return list(range(1, max_ep + 1))

    tokens = re.split(r'[,;\s]+', s)
    if len(tokens) == 2 and tokens[0].isdigit() and tokens[1].isdigit() and "-" not in s:
        start_num, end_num = int(tokens[0]), int(tokens[1])
        if start_num < end_num:
            return list(range(max(1, start_num), min(max_ep, end_num) + 1))

    result = set()
    for token in tokens:
        if not token:
            continue
        m_range = re.match(r'^(\d+)(?:\-|\.\.)(\d+)$', token)
        if m_range:
            start_num = int(m_range.group(1))
            end_num = int(m_range.group(2))
            if start_num > end_num:
                start_num, end_num = end_num, start_num
            for ep_i in range(max(1, start_num), min(max_ep, end_num) + 1):
                result.add(ep_i)
        elif token.isdigit():
            ep_i = int(token)
            if 1 <= ep_i <= max_ep:
                result.add(ep_i)

    return sorted(list(result))


async def queue_episodes_batch(
    client: Client,
    message: Message,
    slug: str,
    source: str = "phimapi",
    server_idx: int = 0,
    ep_numbers: list = None,
    mode: str = "seq",
    force: bool = False,
    desired_quality: str = None
) -> dict:
    """Đưa danh sách tập phim vào hàng đợi tải với cơ chế chống trùng lặp thông minh"""
    if mode == "seq":
        db.set_concurrency_limit(1)
    elif mode == "par":
        db.set_concurrency_limit(2)

    detail = await crawler.get_movie_detail(slug, source=source)
    if not detail:
        return {"success": False, "error": "Không lấy được thông tin chi tiết phim từ API."}

    movie = detail.get("movie", {})
    episodes = detail.get("episodes", [])
    if not episodes or server_idx >= len(episodes):
        return {"success": False, "error": "Server tập phim không tồn tại hoặc rỗng."}

    server_obj = episodes[server_idx]
    server_data = server_obj.get("server_data", [])
    total_eps = len(server_data)
    if total_eps == 0:
        return {"success": False, "error": "Phim chưa có tập nào trên server này."}

    s_name = " ".join(str(server_obj.get("server_name", "")).split()).strip()
    server_tag = ""
    if "Thuyết Minh" in s_name or "Thuyết minh" in s_name:
        server_tag = "Thuyết Minh"
    elif "Lồng Tiếng" in s_name or "Lồng tiếng" in s_name:
        server_tag = "Lồng Tiếng"
    elif "Vietsub" in s_name or "vietsub" in s_name:
        server_tag = "Vietsub"
    elif s_name:
        server_tag = s_name

    movie_name = movie.get("name") or slug
    movie_quality = normalize_quality(movie.get("quality", "1080"))
    quality = normalize_quality(desired_quality) if desired_quality else movie_quality
    poster_url = movie.get("thumb_url") or movie.get("poster_url")
    audio_tag = server_tag or movie.get("lang", "")

    # Trích xuất mã TMDB ID nếu có trong movie metadata
    tmdb_raw = movie.get("tmdb")
    tmdb_id = None
    if isinstance(tmdb_raw, dict):
        tmdb_id = tmdb_raw.get("id")
    elif tmdb_raw:
        tmdb_id = str(tmdb_raw).strip()
    if tmdb_id and str(tmdb_id).lower() in ("none", "null", "0", ""):
        tmdb_id = None

    if not ep_numbers:
        target_indices = list(range(total_eps))
    else:
        target_indices = [n - 1 for n in ep_numbers if 1 <= n <= total_eps]

    added_count = 0
    skipped_count = 0

    for ep_idx in target_indices:
        stream_info = await crawler.extract_episode_stream(detail, server_idx=server_idx, ep_idx=ep_idx)
        if not stream_info or not stream_info.get("stream_url"):
            skipped_count += 1
            continue

        ep_name = stream_info.get("ep_name", f"Tập {ep_idx + 1}")
        ep_slug = stream_info.get("ep_slug", f"tap-{ep_idx + 1}")
        clean_title = f"{movie_name} - {ep_name}"
        if audio_tag:
            clean_title = f"{clean_title} ({audio_tag})"
        stream_url = stream_info["stream_url"]
        referer = stream_info.get("referer", "https://phimapi.com/")

        item_id = db.compute_item_id(source, slug, server_tag, ep_name)
        stream_hash = db.compute_stream_hash(stream_url)

        # Chống tải trùng lặp: Nếu đã tải và không bật force thì tự động bỏ qua
        if not force and db.is_item_downloaded(item_id=item_id, stream_hash=stream_hash, slug=slug, ep_name=ep_name, title=clean_title):
            skipped_count += 1
            continue

        selected = {
            "url": stream_url,
            "referer": referer,
            "qualities": [quality],
            "file_size": 0,
            "sub_url": stream_info.get("sub_url"),
            "subtitles": stream_info.get("subtitles", [])
        }
        task = {
            "title": clean_title,
            "page_url": f"https://{source}.crawler/{slug}",
            "thumbnail": poster_url,
            "crawler_meta": {
                "item_id": item_id,
                "source": source,
                "slug": slug,
                "server_name": server_tag,
                "ep_name": ep_name,
                "ep_slug": ep_slug,
                "stream_hash": stream_hash,
                "tmdb_id": tmdb_id,
                "link_embed": stream_info.get("link_embed", ""),
                "sub_url": stream_info.get("sub_url")
            }
        }

        await enqueue_download_job(
            client=client,
            message=message,
            task=task,
            selected=selected,
            idx=0,
            quality=quality,
            reuse_message=False,
            silent=True
        )
        added_count += 1
        await asyncio.sleep(0.04)

    return {
        "success": True,
        "movie_name": movie_name,
        "added": added_count,
        "skipped": skipped_count,
        "total_eps": total_eps,
        "quality": quality,
        "mode": mode
    }


# ==========================================================
# 1. TÌM KIẾM PHIM ĐA NGUỒN TỰ ĐỘNG (/find, /phim, /timkiem)
# ==========================================================
@bot.on_message((filters.command(["find", "phim", "timkiem"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_find_movie(client: Client, message: Message):
    """Tìm kiếm phim đồng thời từ các nguồn tốc độ cao (KKPhim, VSMov)"""
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        reply = await message.reply_text(
            "⚠️ <b>Vui lòng nhập tên phim cần tìm!</b>\n\n"
            "👉 <i>Ví dụ:</i>\n"
            "• <code>/find Người Nhện</code>\n"
            "• <code>/find Ngọc Điệm Thu</code>\n"
            "• <code>/find One Piece</code>\n\n"
            "💡 <i>MovieBot sẽ tự động quét đồng thời cả 2 kho phim: KKPhim và VSMov!</i>",
            reply_markup=build_reply_keyboard()
        )
        asyncio.create_task(auto_delete_message(reply, 20))
        return

    keyword = args[1].strip()
    status_msg = await message.reply_text(f"🔍 Đang quét kho phim tìm: <b>{html.escape(keyword)}</b>...")

    try:
        items = await crawler.search_all_sources(keyword)
        if not items:
            await status_msg.edit_text(
                f"❌ Không tìm thấy phim nào khớp với từ khóa: <b>{html.escape(keyword)}</b> trên các nguồn (KKPhim, VSMov).\n"
                f"💡 <i>Gợi ý: Thử tìm bằng tên tiếng Anh hoặc từ khóa ngắn hơn.</i>"
            )
            asyncio.create_task(auto_delete_message(status_msg, 20))
            return

        buttons = []
        for item in items[:15]:  # Hiển thị tối đa 15 kết quả phù hợp nhất
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            src_key = item.get("source", "phimapi")
            src_tag = SOURCE_LABELS.get(src_key, src_key.upper())

            label = f"🎬 [{src_tag}] {name} ({year})" if year else f"🎬 [{src_tag}] {name}"
            cb_data = f"kp_v:{slug[:36]}:{src_key[:7]}:0"
            buttons.append([InlineKeyboardButton(label[:45], callback_data=cb_data)])

        buttons.append([InlineKeyboardButton("❌ Đóng tìm kiếm", callback_data="kp_close")])
        markup = InlineKeyboardMarkup(buttons)

        await status_msg.edit_text(
            f"🎬 <b>Tìm thấy {len(items)} kết quả cho từ khóa:</b> <code>{html.escape(keyword)}</code>\n"
            f"👇 <i>Bấm vào phim từ nguồn bạn muốn để xem danh sách tập và tải về:</i>",
            reply_markup=markup
        )
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Có lỗi xảy ra khi tìm phim: {e}")
        asyncio.create_task(auto_delete_message(status_msg, 15))


# ==========================================================
# 2. PHIM MỚI CẬP NHẬT (/phimmoi, /hot)
# ==========================================================
@bot.on_message((filters.command(["phimmoi", "hot"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_latest_movies(client: Client, message: Message):
    """Lấy danh sách các phim mới cập nhật hôm nay"""
    active_src = crawler.get_active_source()
    src_title = SOURCE_LABELS.get(active_src, active_src.upper())
    status_msg = await message.reply_text(f"🔥 Đang lấy top phim mới cập nhật từ <b>{src_title}</b>...")

    try:
        items = await crawler.get_latest_movies(page=1, source=active_src)
        if not items:
            await status_msg.edit_text(f"❌ Chưa nạp được danh sách phim mới từ nguồn <b>{src_title}</b>.")
            return

        buttons = []
        # Hàng nút chọn nhanh nguồn xem phim mới
        src_row = []
        for k, v in SOURCE_LABELS.items():
            bullet = "🔘" if k == active_src else "⚪"
            src_row.append(InlineKeyboardButton(f"{bullet} {v}", callback_data=f"kp_lsrc:{k}"))
        buttons.append(src_row)

        for item in items[:12]:
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            label = f"🔥 {name} ({year})" if year else f"🔥 {name}"
            buttons.append([InlineKeyboardButton(label[:45], callback_data=f"kp_v:{slug[:36]}:{active_src[:7]}:0")])

        buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])
        markup = InlineKeyboardMarkup(buttons)

        await status_msg.edit_text(
            f"🔥 <b>Top phim mới cập nhật hôm nay:</b>\n"
            f"📡 <b>Nguồn:</b> {src_title}\n"
            f"👇 <i>Chọn phim để xem danh sách tập và tải về kho Telegram:</i>",
            reply_markup=markup
        )
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Lỗi: {e}")


@bot.on_callback_query(filters.regex(r"^kp_lsrc:([a-z]+)"))
async def cb_switch_latest_source(client: Client, callback_query: CallbackQuery):
    """Chuyển đổi nguồn khi xem danh sách phim mới trực tiếp trên tin nhắn hiện tại"""
    new_src = callback_query.matches[0].group(1)
    db.set_crawler_source(new_src)
    src_title = SOURCE_LABELS.get(new_src, new_src.upper())
    await callback_query.answer(f"🌐 Nguồn: {src_title}")

    try:
        items = await crawler.get_latest_movies(page=1, source=new_src)
        if not items:
            await callback_query.answer(f"❌ Chưa nạp được danh sách phim mới từ nguồn {src_title}.", show_alert=True)
            return

        buttons = []
        src_row = []
        for k, v in SOURCE_LABELS.items():
            bullet = "🔘" if k == new_src else "⚪"
            src_row.append(InlineKeyboardButton(f"{bullet} {v}", callback_data=f"kp_lsrc:{k}"))
        buttons.append(src_row)

        for item in items[:12]:
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            label = f"🔥 {name} ({year})" if year else f"🔥 {name}"
            buttons.append([InlineKeyboardButton(label[:45], callback_data=f"kp_v:{slug[:42]}:{new_src[:7]}:0")])

        buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])
        markup = InlineKeyboardMarkup(buttons)

        try:
            await callback_query.message.edit_text(
                f"🔥 <b>Top phim mới cập nhật hôm nay:</b>\n"
                f"📡 <b>Nguồn:</b> {src_title}\n"
                f"👇 <i>Chọn phim để xem danh sách tập và tải về kho Telegram:</i>",
                reply_markup=markup
            )
        except errors.MessageNotModified:
            pass
    except Exception as e:
        logger.error(f"Lỗi switch source phim mới: {e}")


# ==========================================================
# 3. XEM CHI TIẾT PHIM & TẤT CẢ CÁC TẬP (KHÔNG PHÂN TRANG)
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_v:([^:]+):([a-z]+):(\d+)(?::([a-z0-9]+))?"))
async def cb_view_movie(client: Client, callback_query: CallbackQuery):
    """Hiển thị chi tiết phim và toàn bộ danh sách tập không cần phân trang"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    chosen_quality = callback_query.matches[0].group(4) if (len(callback_query.matches[0].groups()) >= 4 and callback_query.matches[0].group(4)) else "1080"
    if chosen_quality not in ("1080", "720", "480", "360"):
        chosen_quality = "1080"

    # Lưu lại danh sách phim trước đó nếu đang chuyển từ bảng danh sách sang chi tiết
    if callback_query.message:
        chat_id = callback_query.message.chat.id
        msg_id = callback_query.message.id
        curr_text = callback_query.message.text
        if curr_text and "Chọn tập cần tải" not in curr_text and "📡 Server:" not in curr_text:
            text_html = curr_text.html if hasattr(curr_text, "html") else str(curr_text)
            save_crawler_back_state(chat_id, msg_id, text_html, callback_query.message.reply_markup)

    try:
        detail = await crawler.get_movie_detail(slug, source=source)
        if not detail:
            await callback_query.answer("❌ Không thể lấy thông tin phim này từ nguồn đã chọn.", show_alert=True)
            return

        movie = detail.get("movie", {})
        episodes = detail.get("episodes", [])

        name = movie.get("name") or slug
        orig_name = movie.get("origin_name", "")
        year = movie.get("year", "")
        quality = movie.get("quality", "HD")
        lang = movie.get("lang", "Vietsub")
        content = movie.get("content", "").replace("<p>", "").replace("</p>", "").strip()
        if len(content) > 160:
            content = content[:160] + "..."

        src_label = SOURCE_LABELS.get(source, source.upper())
        text_lines = [
            f"🎬 <b>{html.escape(name)}</b>",
        ]
        if orig_name:
            text_lines.append(f"📌 <i>Tên gốc:</i> {html.escape(orig_name)}")
        text_lines.append(f"📅 <b>Năm:</b> {year} | <b>Chất lượng:</b> {quality} | <b>Bản:</b> {lang}")
        text_lines.append(f"📡 <b>Nguồn:</b> {src_label}")

        tmdb_obj = movie.get("tmdb")
        tmdb_id = None
        if isinstance(tmdb_obj, dict):
            tmdb_id = tmdb_obj.get("id")
        elif tmdb_obj:
            tmdb_id = str(tmdb_obj).strip()
        if tmdb_id and str(tmdb_id).lower() not in ("none", "null", "0", ""):
            text_lines.append(f"🏷 <b>Mã TMDB:</b> <code>#tmdb_{tmdb_id}</code>")

        if content:
            text_lines.append(f"\n📖 <i>{html.escape(content)}</i>")

        text_lines.append("\n👇 <b>Chọn tập cần tải hoặc tải toàn bộ:</b>")

        btn_rows = []
        if episodes:
            if server_idx >= len(episodes):
                server_idx = 0
            server = episodes[server_idx]
            server_raw = server.get("server_name", "Vietsub")
            server_name = " ".join(str(server_raw).split()).strip() or "Vietsub"
            server_data = server.get("server_data", [])
            total_eps = len(server_data)

            # Nếu có nhiều server, thêm hàng nút chọn server
            if len(episodes) > 1:
                srv_btns = []
                for s_i, s_item in enumerate(episodes[:4]):
                    s_raw = s_item.get("server_name", f"Server #{s_i+1}")
                    s_clean = " ".join(str(s_raw).split()).strip() or f"Server #{s_i+1}"
                    badge = "🔘" if s_i == server_idx else "⚪"
                    srv_btns.append(InlineKeyboardButton(f"{badge} {s_clean[:14]}", callback_data=f"kp_v:{slug[:26]}:{source[:7]}:{s_i}:{chosen_quality}"))
                btn_rows.append(srv_btns)

            # Hàng nút chọn chất lượng (1080p FHD Mặc định, 720p HD, 480p SD)
            q_options = [
                ("1080", "1080p FHD"),
                ("720", "720p HD"),
                ("480", "480p SD")
            ]
            q_btns = []
            for q_code, q_label in q_options:
                q_badge = "🔘" if q_code == chosen_quality else "⚪"
                q_btns.append(InlineKeyboardButton(f"{q_badge} {q_label}", callback_data=f"kp_v:{slug[:26]}:{source[:7]}:{server_idx}:{q_code}"))
            btn_rows.append(q_btns)

            q_badge_title = "1080p FHD (Mặc định)" if chosen_quality == "1080" else f"{chosen_quality}p"
            text_lines.append(f"📡 <i>Server:</i> <b>{html.escape(server_name)}</b> ({total_eps} tập)")
            text_lines.append(f"🎞 <i>Chất lượng tải:</i> <b>{q_badge_title}</b>")

            downloaded_indices = db.get_downloaded_ep_indices_for_movie(slug=slug, title_prefix=name)
            if downloaded_indices:
                text_lines.append(f"✅ <i>Đã tải:</i> <b>{len(downloaded_indices)}/{total_eps} tập</b>")

            # Render TRỌN BỘ TẤT CẢ CÁC TẬP không cần phân trang (3 tập mỗi hàng)
            row = []
            for ep_idx, ep in enumerate(server_data):
                ep_num = ep_idx + 1
                ep_name = ep.get("name", f"Tập {ep_num}")
                is_dl = (ep_num in downloaded_indices)
                badge = "✅" if is_dl else "📥"
                row.append(InlineKeyboardButton(f"{badge} {ep_name[:12]}", callback_data=f"kp_d:{slug[:24]}:{source[:7]}:{server_idx}:{ep_idx}:{chosen_quality}"))
                if len(row) == 3:
                    btn_rows.append(row)
                    row = []
            if row:
                btn_rows.append(row)

            # Nút tải theo khoảng & Nút tải toàn bộ
            if total_eps > 1:
                remaining_nums = [i + 1 for i in range(total_eps) if (i + 1) not in downloaded_indices]
                if remaining_nums and len(remaining_nums) < total_eps:
                    rem_start = min(remaining_nums)
                    rem_end = max(remaining_nums)
                    btn_rows.append([
                        InlineKeyboardButton(f"⚡ Tải tiếp tập ({rem_start}-{rem_end}): Tuần tự", callback_data=f"kp_rng:{slug[:24]}:{source[:7]}:{server_idx}:{rem_start}:{rem_end}:seq:{chosen_quality}"),
                        InlineKeyboardButton(f"🚀 Song song ({rem_start}-{rem_end})", callback_data=f"kp_rng:{slug[:24]}:{source[:7]}:{server_idx}:{rem_start}:{rem_end}:par:{chosen_quality}")
                    ])

                btn_rows.append([
                    InlineKeyboardButton(f"🔄 Tải trọn bộ: Tuần tự ({total_eps} tập)", callback_data=f"kp_all:{slug[:26]}:{source[:7]}:{server_idx}:seq:{chosen_quality}"),
                    InlineKeyboardButton(f"⚡ Song song ({total_eps} tập)", callback_data=f"kp_all:{slug[:26]}:{source[:7]}:{server_idx}:par:{chosen_quality}")
                ])
                btn_rows.append([
                    InlineKeyboardButton("🔢 Tải theo khoảng tập", callback_data=f"kp_ask_range:{slug[:26]}:{source[:7]}:{server_idx}:{chosen_quality}")
                ])
            elif total_eps == 1:
                is_dl = (1 in downloaded_indices)
                full_label = "✅ Đã tải (Bấm để tải lại)" if is_dl else "📥 Tải phim (Full)"
                btn_rows.append([
                    InlineKeyboardButton(full_label, callback_data=f"kp_d:{slug[:24]}:{source[:7]}:{server_idx}:0:{chosen_quality}")
                ])

        # Hàng nút điều hướng: Nút Quay lại chọn phim/nguồn và Nút Đóng
        btn_rows.append([
            InlineKeyboardButton("🔙 Quay lại chọn phim/nguồn", callback_data="kp_back"),
            InlineKeyboardButton("❌ Đóng", callback_data="kp_close")
        ])

        try:
            await callback_query.message.edit_text(
                "\n".join(text_lines),
                reply_markup=InlineKeyboardMarkup(btn_rows)
            )
            await callback_query.answer()
        except errors.MessageNotModified:
            await callback_query.answer("✅ Đang hiển thị bản này!")
            return

    except errors.MessageNotModified:
        try:
            await callback_query.answer("✅ Đang hiển thị bản này!")
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Lỗi hiển thị phim {slug}: {e}", exc_info=True)
        try:
            await callback_query.answer("⚠️ Lỗi hiển thị phim!", show_alert=True)
        except Exception:
            pass


# ==========================================================
# 4. TẢI 1 TẬP PHIM CỤ THỂ
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_d:([^:]+):([a-z]+):(\d+):(\d+)(?::([a-z0-9]+))?"))
async def cb_download_episode(client: Client, callback_query: CallbackQuery):
    """Tải 1 tập phim cụ thể và đưa vào hàng đợi MovieBot"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    ep_idx = int(callback_query.matches[0].group(4))
    chosen_quality = callback_query.matches[0].group(5) if (len(callback_query.matches[0].groups()) >= 5 and callback_query.matches[0].group(5)) else "1080"
    if chosen_quality not in ("1080", "720", "480", "360"):
        chosen_quality = "1080"

    await callback_query.answer("Đang lấy luồng video...")

    try:
        detail = await crawler.get_movie_detail(slug, source=source)
        if not detail:
            await callback_query.message.reply_text("❌ Không lấy được thông tin tập phim.")
            return

        movie = detail.get("movie", {})
        stream_info = await crawler.extract_episode_stream(detail, server_idx=server_idx, ep_idx=ep_idx)
        
        # Kiểm tra xem có luồng direct stream hợp lệ không
        if not stream_info or not stream_info.get("stream_url"):
            src_tag = SOURCE_LABELS.get(source, source.upper())
            buttons = [
                [InlineKeyboardButton("🔍 Tìm kiếm trên KKPhim & VSMov", callback_data=f"kp_find_other:{slug[:36]}"),
                 InlineKeyboardButton("❌ Đóng", callback_data="kp_close")]
            ]
            markup = InlineKeyboardMarkup(buttons)
            await callback_query.message.reply_text(
                f"⚠️ <b>Nguồn {src_tag} hiện không cung cấp luồng tải trực tiếp cho tập này!</b>\n\n"
                f"👉 <b>Gợi ý:</b> Hãy bấm nút bên dưới để tìm và tải bản phim tương ứng từ nguồn khác.",
                reply_markup=markup
            )
            return

        stream_url = stream_info["stream_url"]
        movie_name = movie.get("name") or slug
        ep_name = stream_info.get("ep_name", "Tập 01")
        movie_quality = normalize_quality(movie.get("quality", "1080"))
        quality = normalize_quality(chosen_quality) if chosen_quality else movie_quality

        # Trích xuất mã TMDB ID nếu có
        tmdb_raw = movie.get("tmdb")
        tmdb_id = None
        if isinstance(tmdb_raw, dict):
            tmdb_id = tmdb_raw.get("id")
        elif tmdb_raw:
            tmdb_id = str(tmdb_raw).strip()
        if tmdb_id and str(tmdb_id).lower() in ("none", "null", "0", ""):
            tmdb_id = None

        episodes = detail.get("episodes", [])
        server_tag = ""
        if episodes and server_idx < len(episodes):
            s_name = " ".join(str(episodes[server_idx].get("server_name", "")).split()).strip()
            if "Thuyết Minh" in s_name or "Thuyết minh" in s_name:
                server_tag = "Thuyết Minh"
            elif "Lồng Tiếng" in s_name or "Lồng tiếng" in s_name:
                server_tag = "Lồng Tiếng"
            elif "Vietsub" in s_name or "vietsub" in s_name:
                server_tag = "Vietsub"
            elif s_name:
                server_tag = s_name

        audio_tag = server_tag or movie.get("lang", "Vietsub")
        clean_title = f"{movie_name} - {ep_name}"
        if audio_tag:
            clean_title = f"{clean_title} ({audio_tag})"

        referer = stream_info.get("referer", "https://phimapi.com/")
        poster_url = movie.get("thumb_url") or movie.get("poster_url")

        item_id = db.compute_item_id(source, slug, server_tag, ep_name)
        stream_hash = db.compute_stream_hash(stream_url)
        is_already_dl = db.is_item_downloaded(item_id=item_id, stream_hash=stream_hash, slug=slug, ep_name=ep_name, title=clean_title)

        selected = {
            "url": stream_url,
            "referer": referer,
            "qualities": [quality],
            "file_size": 0,
            "sub_url": stream_info.get("sub_url"),
            "subtitles": stream_info.get("subtitles", [])
        }
        task = {
            "title": clean_title,
            "page_url": f"https://{source}.crawler/{slug}",
            "thumbnail": poster_url,
            "crawler_meta": {
                "item_id": item_id,
                "source": source,
                "slug": slug,
                "server_name": server_tag,
                "ep_name": ep_name,
                "ep_slug": stream_info.get("ep_slug", ""),
                "stream_hash": stream_hash,
                "tmdb_id": tmdb_id,
                "link_embed": stream_info.get("link_embed", ""),
                "sub_url": stream_info.get("sub_url")
            }
        }

        # Đưa vào hàng đợi tải MovieBot
        await enqueue_download_job(
            client=client,
            message=callback_query.message,
            task=task,
            selected=selected,
            idx=0,
            quality=quality,
            reuse_message=False
        )

        src_tag = SOURCE_LABELS.get(source, source.upper())
        dl_badge = "\n⚠️ <i>(Tập này đã có trong lịch sử tải, đang tải lại theo yêu cầu)</i>" if is_already_dl else ""
        confirm_text = (
            f"✅ <b>Đã thêm vào hàng đợi tải kho phim!</b>\n"
            f"🎬 <b>Phim:</b> {html.escape(clean_title)}\n"
            f"📡 <b>Chất lượng:</b> {quality}p | <b>Nguồn:</b> {src_tag}{dl_badge}\n"
            f"🚀 <i>MovieBot sẽ tự động tải luồng và đăng vào Topic Movie 317!</i>"
        )
        await callback_query.message.reply_text(confirm_text)

    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi khởi tạo tải phim: {e}")


@bot.on_callback_query(filters.regex(r"^kp_find_other:([^:]+)"))
async def cb_find_other_sources(client: Client, callback_query: CallbackQuery):
    slug = callback_query.matches[0].group(1)
    await callback_query.answer("Đang tìm phim trên KKPhim & VSMov...")
    clean_kw = slug.replace("-", " ")
    detail = await crawler.get_movie_detail(slug)
    if detail and detail.get("movie", {}).get("name"):
        clean_kw = detail["movie"]["name"]

    res_all = await crawler.search_all_sources(clean_kw)
    valid_items = res_all
    if not valid_items:
        await callback_query.message.reply_text(f"❌ Không tìm thấy bản thay thế trên KKPhim/VSMov cho: <b>{html.escape(clean_kw)}</b>")
        return

    buttons = []
    for it in valid_items[:8]:
        src = it.get("source", "phimapi")
        src_tag = SOURCE_LABELS.get(src, src.upper())
        name = it.get("name") or "Phim"
        year = it.get("year", "")
        slug_it = it.get("slug", "")
        buttons.append([
            InlineKeyboardButton(f"🎬 [{src_tag}] {name} ({year})", callback_data=f"kp_v:{slug_it[:36]}:{src[:7]}:0")
        ])
    buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])

    await callback_query.message.reply_text(
        f"🔍 <b>CÁC BẢN PHIM HỖ TRỢ TẢI TỐC ĐỘ CAO CHO:</b> <b>{html.escape(clean_kw)}</b>\n"
        f"──────────────────────\n"
        f"👇 <i>Bấm chọn bản [KKPhim] hoặc [VSMov] bên dưới để tải:</i>",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


# ==========================================================
# 5. TẢI TOÀN BỘ PHIM BỘ HOẶC KHOẢNG TẬP
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_all:([^:]+):([a-z]+):(\d+):([a-z]+)(?::([a-z0-9]+))?"))
async def cb_download_all_episodes(client: Client, callback_query: CallbackQuery):
    """Tải toàn bộ các tập của phim bộ với lựa chọn Tuần tự hoặc Song song"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    mode_chosen = callback_query.matches[0].group(4)  # "seq" hoặc "par"
    chosen_quality = callback_query.matches[0].group(5) if (len(callback_query.matches[0].groups()) >= 5 and callback_query.matches[0].group(5)) else "1080"
    if chosen_quality not in ("1080", "720", "480", "360"):
        chosen_quality = "1080"

    mode_label = "Tuần tự" if mode_chosen == "seq" else "Song song"
    await callback_query.answer(f"Đang chuẩn bị tải trọn bộ ({mode_label})...")

    try:
        res = await queue_episodes_batch(
            client=client,
            message=callback_query.message,
            slug=slug,
            source=source,
            server_idx=server_idx,
            ep_numbers=None,
            mode=mode_chosen,
            force=False,
            desired_quality=chosen_quality
        )

        if not res.get("success"):
            await callback_query.message.reply_text(f"⚠️ {res.get('error', 'Lỗi tải phim')}")
            return

        skip_str = f" (Đã tự động bỏ qua <b>{res['skipped']} tập</b> đã tải trước đó)" if res['skipped'] > 0 else ""
        await callback_query.message.reply_text(
            f"✅ <b>Đã thêm {res['added']} tập phim '{html.escape(res['movie_name'])}' ({res.get('quality')}p) vào hàng đợi!</b>\n"
            f"⚙️ <b>Chế độ tải:</b> {mode_label}{skip_str}\n"
            f"🚀 <i>Các tập sẽ tự động tải và upload vào Topic Movie 317.</i>\n"
            f"📋 Dùng lệnh <code>/queue</code> để xem tiến trình tải."
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi: {e}")


@bot.on_callback_query(filters.regex(r"^kp_rng:([^:]+):([a-z]+):(\d+):(\d+):(\d+):([a-z]+)(?::([a-z0-9]+))?"))
async def cb_download_range(client: Client, callback_query: CallbackQuery):
    """Tải khoảng tập cụ thể (vd: từ tập 17 đến 40)"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    start_ep = int(callback_query.matches[0].group(4))
    end_ep = int(callback_query.matches[0].group(5))
    mode_chosen = callback_query.matches[0].group(6)
    chosen_quality = callback_query.matches[0].group(7) if (len(callback_query.matches[0].groups()) >= 7 and callback_query.matches[0].group(7)) else "1080"
    if chosen_quality not in ("1080", "720", "480", "360"):
        chosen_quality = "1080"

    mode_label = "Tuần tự" if mode_chosen == "seq" else "Song song"
    await callback_query.answer(f"Đang chuẩn bị tải tập {start_ep}-{end_ep}...")

    ep_numbers = list(range(start_ep, end_ep + 1))
    try:
        res = await queue_episodes_batch(
            client=client,
            message=callback_query.message,
            slug=slug,
            source=source,
            server_idx=server_idx,
            ep_numbers=ep_numbers,
            mode=mode_chosen,
            force=False,
            desired_quality=chosen_quality
        )

        if not res.get("success"):
            await callback_query.message.reply_text(f"⚠️ {res.get('error', 'Lỗi không xác định')}")
            return

        skip_str = f" (Đã tự động bỏ qua <b>{res['skipped']} tập</b> đã tải)" if res['skipped'] > 0 else ""
        await callback_query.message.reply_text(
            f"✅ <b>Đã thêm {res['added']} tập ({start_ep}-{end_ep}) phim '{html.escape(res['movie_name'])}' ({res.get('quality')}p) vào hàng đợi!</b>\n"
            f"⚙️ <b>Chế độ tải:</b> {mode_label}{skip_str}\n"
            f"🚀 <i>Các tập sẽ tự động tải và upload vào Topic Movie 317.</i>\n"
            f"📋 Dùng lệnh <code>/queue</code> để xem tiến trình tải."
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi: {e}")


@bot.on_callback_query(filters.regex(r"^kp_ask_range:([^:]+):([a-z]+):(\d+)(?::([a-z0-9]+))?"))
async def cb_ask_range(client: Client, callback_query: CallbackQuery):
    """Giao diện chọn khoảng tập trực quan qua nút bấm hoặc tin nhắn reply"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    chosen_quality = callback_query.matches[0].group(4) if (len(callback_query.matches[0].groups()) >= 4 and callback_query.matches[0].group(4)) else "1080"
    if chosen_quality not in ("1080", "720", "480", "360"):
        chosen_quality = "1080"

    chat_id = callback_query.message.chat.id
    user_id = callback_query.from_user.id if callback_query.from_user else 0
    MOVIE_RANGE_WAITING[(chat_id, user_id)] = {
        "slug": slug,
        "source": source,
        "server_idx": server_idx,
        "quality": chosen_quality,
        "updated_at": time.time()
    }

    try:
        detail = await crawler.get_movie_detail(slug, source=source)
        if not detail:
            await callback_query.answer("❌ Không lấy được thông tin chi tiết phim.", show_alert=True)
            return

        movie = detail.get("movie", {})
        m_name = movie.get("name") or slug
        episodes = detail.get("episodes", [])
        if not episodes or server_idx >= len(episodes):
            await callback_query.answer("❌ Không tìm thấy danh sách tập phim.", show_alert=True)
            return

        server_obj = episodes[server_idx]
        server_raw = server_obj.get("server_name", "Vietsub")
        server_name = " ".join(str(server_raw).split()).strip() or "Vietsub"
        eps = server_obj.get("server_data", [])
        total_eps = len(eps)

        downloaded = db.get_downloaded_ep_indices_for_movie(slug=slug, title_prefix=m_name)
        rem_nums = [i + 1 for i in range(total_eps) if (i + 1) not in downloaded]

        btn_rows = []

        # 1. Hàng chọn chất lượng (1080p FHD Mặc định, 720p HD, 480p SD)
        q_options = [
            ("1080", "1080p FHD"),
            ("720", "720p HD"),
            ("480", "480p SD")
        ]
        q_btns = []
        for q_code, q_label in q_options:
            q_badge = "🔘" if q_code == chosen_quality else "⚪"
            q_btns.append(InlineKeyboardButton(f"{q_badge} {q_label}", callback_data=f"kp_ask_range:{slug[:26]}:{source[:7]}:{server_idx}:{q_code}"))
        btn_rows.append(q_btns)

        # 2. Nút tải các tập còn lại nếu đã tải một phần
        if rem_nums and len(rem_nums) < total_eps:
            rem_start = min(rem_nums)
            rem_end = max(rem_nums)
            btn_rows.append([
                InlineKeyboardButton(f"⚡ Tải tiếp tập còn lại ({rem_start}-{rem_end}): Tuần tự", callback_data=f"kp_rng:{slug[:24]}:{source[:7]}:{server_idx}:{rem_start}:{rem_end}:seq:{chosen_quality}"),
                InlineKeyboardButton(f"🚀 Song song ({rem_start}-{rem_end})", callback_data=f"kp_rng:{slug[:24]}:{source[:7]}:{server_idx}:{rem_start}:{rem_end}:par:{chosen_quality}")
            ])

        # 3. Các block khoảng tập thông minh (1-10, 11-20, ...)
        chunk_size = 5 if total_eps <= 15 else 10
        chunk_row = []
        for start in range(1, total_eps + 1, chunk_size):
            end = min(start + chunk_size - 1, total_eps)
            chunk_set = set(range(start, end + 1))
            is_full = chunk_set.issubset(downloaded)
            badge = "✅" if is_full else "📦"
            label = f"{badge} Tập {start}-{end}"
            chunk_row.append(InlineKeyboardButton(label, callback_data=f"kp_rng:{slug[:24]}:{source[:7]}:{server_idx}:{start}:{end}:seq:{chosen_quality}"))
            if len(chunk_row) == 2:
                btn_rows.append(chunk_row)
                chunk_row = []
        if chunk_row:
            btn_rows.append(chunk_row)

        # 4. Tải toàn bộ phim
        btn_rows.append([
            InlineKeyboardButton(f"🔄 Tải trọn bộ: Tuần tự ({total_eps} tập)", callback_data=f"kp_all:{slug[:26]}:{source[:7]}:{server_idx}:seq:{chosen_quality}"),
            InlineKeyboardButton(f"⚡ Song song ({total_eps} tập)", callback_data=f"kp_all:{slug[:26]}:{source[:7]}:{server_idx}:par:{chosen_quality}")
        ])

        # 5. Điều hướng quay lại
        btn_rows.append([
            InlineKeyboardButton("🔙 Quay lại chi tiết phim", callback_data=f"kp_v:{slug[:26]}:{source[:7]}:{server_idx}:{chosen_quality}"),
            InlineKeyboardButton("❌ Đóng", callback_data="kp_close")
        ])

        q_badge_title = "1080p FHD (Mặc định)" if chosen_quality == "1080" else f"{chosen_quality}p"
        text_lines = [
            f"🔢 <b>CHỌN KHOẢNG TẬP CẦN TẢI:</b> <b>{html.escape(m_name)}</b>",
            f"──────────────────────",
            f"📡 <i>Server:</i> <b>{html.escape(server_name)}</b> ({total_eps} tập)",
            f"🎞 <i>Chất lượng tải:</i> <b>{q_badge_title}</b>",
            f"📊 <b>Tổng số:</b> {total_eps} tập | <b>Đã tải:</b> {len(downloaded)} tập | <b>Còn lại:</b> {len(rem_nums)} tập\n",
            f"👇 <b>Thao tác 1 chạm trực quan qua các nút bấm:</b>",
            f"• Bấm <b>📦 Tập X-Y</b> để tải nhanh theo khoảng tương ứng.",
            f"• Hoặc <b>Reply tin nhắn này</b> nếu muốn khoảng tùy biến (vd: <code>17-25</code>)."
        ]

        await callback_query.message.edit_text(
            "\n".join(text_lines),
            reply_markup=InlineKeyboardMarkup(btn_rows)
        )
        await callback_query.answer()
    except errors.MessageNotModified:
        try:
            await callback_query.answer("✅ Đang hiển thị bản này!")
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Lỗi giao diện chọn khoảng tập {slug}: {e}", exc_info=True)
        try:
            await callback_query.answer("⚠️ Lỗi hiển thị khoảng tập!", show_alert=True)
        except Exception:
            pass


@bot.on_message((ALLOWED_GROUP_FILTER | filters.private) & filters.reply & filters.regex(r"^\s*(\d+[\s\-\.]{1,2}\d+|\d+(?:\s*,\s*\d+)*|remaining|all|conlai)\s*(seq|par)?\s*$", re.IGNORECASE))
async def handle_reply_range_download(client: Client, message: Message):
    """Bắt tin nhắn Reply chứa khoảng tập (ví dụ reply '17-40' hoặc '17-40 par')"""
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0

    state = MOVIE_RANGE_WAITING.get((chat_id, user_id))
    if not state and message.reply_to_message and message.reply_to_message.reply_markup:
        for r_item in message.reply_to_message.reply_markup.inline_keyboard:
            for btn in r_item:
                if btn.callback_data and (btn.callback_data.startswith("kp_v:") or btn.callback_data.startswith("kp_ask_range:") or btn.callback_data.startswith("kp_rng:")):
                    parts = btn.callback_data.split(":")
                    if len(parts) >= 4:
                        state = {
                            "slug": parts[1],
                            "source": parts[2],
                            "server_idx": int(parts[3]),
                            "quality": parts[-1] if parts[-1] in ("1080", "720", "480", "360") else "1080"
                        }
                        break
            if state:
                break

    if not state:
        return

    slug = state.get("slug")
    source = state.get("source", "phimapi")
    server_idx = state.get("server_idx", 0)
    desired_quality = state.get("quality", "1080")

    m = re.match(r"^\s*([^\s]+(?:\s+[^\s]+)?)\s*(seq|par)?\s*$", message.text.strip(), re.IGNORECASE)
    if not m:
        return

    range_str = m.group(1)
    mode_chosen = (m.group(2) or "seq").lower()

    detail = await crawler.get_movie_detail(slug, source=source)
    if not detail:
        return
    movie = detail.get("movie", {})
    movie_name = movie.get("name") or slug
    episodes = detail.get("episodes", [])
    if not episodes or server_idx >= len(episodes):
        return
    total_eps = len(episodes[server_idx].get("server_data", []))

    downloaded = db.get_downloaded_ep_indices_for_movie(slug=slug, title_prefix=movie_name)
    rem_nums = [i + 1 for i in range(total_eps) if (i + 1) not in downloaded]

    ep_numbers = parse_episode_range(range_str, max_ep=total_eps, remaining_nums=rem_nums)
    if not ep_numbers:
        await message.reply_text("⚠️ Khoảng tập không hợp lệ. Vui lòng thử lại ví dụ: <code>17-40</code>")
        return

    res = await queue_episodes_batch(
        client=client,
        message=message,
        slug=slug,
        source=source,
        server_idx=server_idx,
        ep_numbers=ep_numbers,
        mode=mode_chosen,
        force=False,
        desired_quality=desired_quality
    )

    mode_label = "Tuần tự" if mode_chosen == "seq" else "Song song"
    skip_str = f" (Đã bỏ qua <b>{res['skipped']} tập</b> đã tải)" if res['skipped'] > 0 else ""
    await message.reply_text(
        f"✅ <b>Đã thêm {res['added']} tập phim '{html.escape(res['movie_name'])}' vào hàng đợi!</b>\n"
        f"⚙️ <b>Chế độ tải:</b> {mode_label}{skip_str}\n"
        f"📋 Dùng lệnh <code>/queue</code> để theo dõi tiến trình."
    )


@bot.on_message((filters.command(["dl", "download_episodes", "tapphim"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_download_range(client: Client, message: Message):
    """Lệnh tải tập theo khoảng: /dl <slug_hoặc_tên> <khoảng_tập> [seq|par] [source]"""
    args = message.text.split()[1:]
    if len(args) < 2:
        await message.reply_text(
            "📖 <b>HƯỚNG DẪN TẢI PHIM THEO KHOẢNG TẬP:</b>\n"
            "──────────────────────\n"
            "👉 <b>Cú pháp:</b>\n"
            "• <code>/dl &lt;slug_phim&gt; &lt;khoảng_tập&gt; [seq|par]</code>\n\n"
            "👉 <i>Ví dụ:</i>\n"
            "• <code>/dl lan-huong-nhu-co 17-40</code> (Tải từ tập 17 đến 40 tuần tự)\n"
            "• <code>/dl lan-huong-nhu-co 17-40 par</code> (Tải từ tập 17 đến 40 song song)\n"
            "• <code>/dl lan-huong-nhu-co remaining</code> (Tự động tải các tập còn lại)\n"
            "• <code>/dl lan-huong-nhu-co all</code> (Tải toàn bộ các tập)\n"
            "• <code>/dl lan-huong-nhu-co 1,3,5-10</code>\n\n"
            "💡 <i>Hệ thống tự động bỏ qua các tập đã tải trước đó để tránh trùng lặp!</i>"
        )
        return

    slug_query = args[0].strip()
    range_str = args[1].strip()
    mode_chosen = "seq"
    source = crawler.get_active_source()
    desired_quality = None
    force_download = False

    for extra_arg in args[2:]:
        a_low = extra_arg.lower().strip()
        if a_low in ("par", "songsong", "dual"):
            mode_chosen = "par"
        elif a_low in ("seq", "tuantu", "single"):
            mode_chosen = "seq"
        elif a_low in SOURCE_LABELS:
            source = a_low
        elif a_low in ("kkphim", "phimapi"):
            source = "phimapi"
        elif a_low in ("force", "re-download", "redownload"):
            force_download = True
        elif re.match(r"^(2160|1440|1080|720|480|360|4k|2k|fhd|hd|sd)p?$", a_low):
            desired_quality = a_low

    detail = await crawler.get_movie_detail(slug_query, source=source)
    if not detail:
        items = await crawler.search_movie(slug_query, source=source)
        if items:
            slug_query = items[0].get("slug", slug_query)
            source = items[0].get("source", source)
            detail = await crawler.get_movie_detail(slug_query, source=source)

    if not detail:
        await message.reply_text(f"❌ Không tìm thấy phim khớp với slug/tên: <code>{html.escape(slug_query)}</code>")
        return

    movie = detail.get("movie", {})
    movie_name = movie.get("name") or slug_query
    episodes = detail.get("episodes", [])
    if not episodes:
        await message.reply_text(f"❌ Phim '{html.escape(movie_name)}' chưa có tập phim nào từ nguồn {source}.")
        return

    server_idx = 0
    total_eps = len(episodes[server_idx].get("server_data", []))

    downloaded = db.get_downloaded_ep_indices_for_movie(slug=slug_query, title_prefix=movie_name)
    rem_nums = [i + 1 for i in range(total_eps) if (i + 1) not in downloaded]

    ep_numbers = parse_episode_range(range_str, max_ep=total_eps, remaining_nums=rem_nums)
    if not ep_numbers:
        await message.reply_text(f"⚠️ Khoảng tập '{range_str}' không hợp lệ (Phim có tổng cộng {total_eps} tập).")
        return

    status_msg = await message.reply_text(f"⏳ Đang nạp {len(ep_numbers)} tập phim '{html.escape(movie_name)}' vào hàng đợi...")

    res = await queue_episodes_batch(
        client=client,
        message=message,
        slug=slug_query,
        source=source,
        server_idx=server_idx,
        ep_numbers=ep_numbers,
        mode=mode_chosen,
        force=force_download,
        desired_quality=desired_quality
    )

    mode_label = "Tuần tự" if mode_chosen == "seq" else "Song song"
    skip_str = f" (Đã tự động bỏ qua <b>{res['skipped']} tập</b> đã tải)" if res['skipped'] > 0 else ""
    await status_msg.edit_text(
        f"✅ <b>Đã thêm {res['added']} tập phim '{html.escape(res['movie_name'])}' ({res.get('quality')}p) vào hàng đợi!</b>\n"
        f"⚙️ <b>Chế độ tải:</b> {mode_label}{skip_str}\n"
        f"🚀 <i>Các tập sẽ tự động tải và upload vào Topic Movie 317.</i>\n"
        f"📋 Dùng lệnh <code>/queue</code> để xem tiến trình."
    )


# ==========================================================
# 6. ĐỔI CHẾ ĐỘ TẢI TUẦN TỰ / SONG SONG (/concurrency, /parallel)
# ==========================================================
@bot.on_message((filters.command(["concurrency", "parallel", "tuantu", "mode_dl"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_toggle_concurrency(client: Client, message: Message):
    """Lệnh đổi chế độ tải Tuần tự (1 job) hoặc Song song (2 job)"""
    args = message.command if hasattr(message, "command") and message.command else []
    if len(args) >= 2:
        val = args[1].lower().strip()
        if val in ("1", "seq", "tuantu", "single", "one"):
            db.set_concurrency_limit(1)
        elif val in ("2", "par", "songsong", "dual", "two"):
            db.set_concurrency_limit(2)

    limit = db.get_concurrency_limit()
    curr_label = "🔄 Tuần tự (1 job/lần)" if limit == 1 else "⚡ Song song (2 job cùng lúc)"

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Tuần tự (1 job/lần)", callback_data="set_conc:1"),
            InlineKeyboardButton("⚡ Song song (2 job/lần)", callback_data="set_conc:2")
        ],
        [InlineKeyboardButton("❌ Đóng", callback_data="kp_close")]
    ])

    await message.reply_text(
        f"⚙️ <b>CÀI ĐẶT CHẾ ĐỘ TẢI PHIM:</b>\n\n"
        f"📌 <b>Trạng thái hiện tại:</b> <code>{curr_label}</code>\n\n"
        f"💡 <b>Lựa chọn phù hợp:</b>\n"
        f"• <b>Tuần tự (1 job):</b> Tải xong 1 tập rồi mới tải tập tiếp theo. Rất an toàn, tiết kiệm RAM/đĩa, không lo nghẽn mạng và hạn chế tối đa Telegram FloodWait khi tải phim bộ nhiều tập.\n"
        f"• <b>Song song (2 job):</b> Tải đồng thời 2 tập cùng lúc để tối đa hóa băng thông mạng khi cần tải gấp.\n\n"
        f"👇 <i>Bấm nút bên dưới để chuyển đổi ngay:</i>",
        reply_markup=markup
    )


@bot.on_callback_query(filters.regex(r"^set_conc:(\d+)"))
async def cb_set_concurrency(client: Client, callback_query: CallbackQuery):
    """Callback cài đặt số lượng job tải đồng thời"""
    limit = int(callback_query.matches[0].group(1))
    db.set_concurrency_limit(limit)
    label = "🔄 Tuần tự (1 job/lần)" if limit == 1 else "⚡ Song song (2 job cùng lúc)"
    await callback_query.answer(f"✅ Đã chuyển sang: {label}", show_alert=True)

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Tuần tự (1 job/lần)", callback_data="set_conc:1"),
            InlineKeyboardButton("⚡ Song song (2 job/lần)", callback_data="set_conc:2")
        ],
        [InlineKeyboardButton("❌ Đóng", callback_data="kp_close")]
    ])

    try:
        await callback_query.message.edit_text(
            f"⚙️ <b>CÀI ĐẶT CHẾ ĐỘ TẢI PHIM:</b>\n\n"
            f"📌 <b>Trạng thái hiện tại:</b> <code>{label}</code>\n\n"
            f"✅ <i>Cài đặt đã được lưu vào hệ thống!</i>",
            reply_markup=markup
        )
    except Exception:
        pass


# ==========================================================
# 7. XỬ LÝ CÁC NÚT BẤM TRÊN REPLY KEYBOARD & INLINE MENU
# ==========================================================
def build_search_prompt_markup() -> InlineKeyboardMarkup:
    """Nút bấm hỗ trợ khi mở tìm kiếm trực quan"""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎛 Mở Studio Lọc Phim Kết Hợp", callback_data="menu_filter_studio")],
        [InlineKeyboardButton("🔥 Xem Danh Sách Phim Mới Hot", callback_data="menu_latest_movies")],
        [InlineKeyboardButton("❌ Hủy tìm kiếm", callback_data="cancel_search_state")]
    ])


async def start_interactive_search(client: Client, message: Message):
    """Bắt đầu phiên tìm kiếm phim trực quan không cần gõ lệnh"""
    chat_id = message.chat.id
    WAITING_SEARCH_CHATS[chat_id] = time.time()
    prompt_text = (
        "🔍 <b>TÌM KIẾM PHIM TRỰC QUAN (AUTO SEARCH)</b>\n"
        "──────────────────────\n"
        "👇 <b>Gửi trực tiếp TÊN PHIM bạn muốn xem vào khung chat:</b>\n\n"
        "• <i>Ví dụ:</i> <code>Người Nhện</code>, <code>One Piece</code>, <code>Lan Hương Như Cố</code>...\n\n"
        "✨ <b>Không cần gõ bất kỳ câu lệnh nào!</b> MovieBot sẽ tự động quét cả 2 kho phim (KKPhim & VSMov) và hiển thị danh sách tập để bạn bấm tải ngay lập tức."
    )
    await message.reply_text(prompt_text, reply_markup=build_search_prompt_markup())


@bot.on_callback_query(filters.regex(r"^cancel_search_state$"))
async def cb_cancel_search_state(client: Client, callback_query: CallbackQuery):
    """Hủy trạng thái chờ nhập tên phim"""
    chat_id = callback_query.message.chat.id
    WAITING_SEARCH_CHATS.pop(chat_id, None)
    await callback_query.answer("Đã hủy chế độ tìm kiếm.", show_alert=False)
    try:
        await callback_query.message.edit_text(
            "❌ <i>Đã đóng chế độ tìm kiếm trực quan. Bạn có thể bấm nút '🔍 Tìm phim' hoặc '🎛 Studio Lọc Phim' bất cứ lúc nào!</i>"
        )
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_filter_studio$"))
async def cb_menu_filter_studio(client: Client, callback_query: CallbackQuery):
    """Mở Studio Lọc Phim Kết Hợp từ Menu Dashboard"""
    await callback_query.answer()
    active_src = crawler.get_active_source()
    src_code = CF_SRC_REV.get(active_src, "kp")
    text = build_filter_studio_text(src=src_code)
    markup = build_filter_studio_markup(src=src_code)
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except Exception:
        await callback_query.message.reply_text(text, reply_markup=markup)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^🔍 Tìm phim$"))
async def reply_btn_find_movie(client: Client, message: Message):
    """Bấm nút '🔍 Tìm phim' trên bàn phím Reply Keyboard"""
    await start_interactive_search(client, message)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^(🎛 Studio Lọc Phim|🎛 Bộ lọc phim)$"))
async def reply_btn_filter_studio(client: Client, message: Message):
    """Bấm nút '🎛 Studio Lọc Phim' trên bàn phím Reply Keyboard"""
    active_src = crawler.get_active_source()
    src_code = CF_SRC_REV.get(active_src, "kp")
    text = build_filter_studio_text(src=src_code)
    markup = build_filter_studio_markup(src=src_code)
    await message.reply_text(text, reply_markup=markup)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^(🔄 Đồng bộ \(Sync\)|🔄 Đồng bộ phim|🔄 Sync)$"))
async def reply_btn_sync_hub(client: Client, message: Message):
    """Bấm nút '🔄 Đồng bộ (Sync)' trên bàn phím Reply Keyboard"""
    from modules.sync_forward import get_sync_cap_menu_text_and_markup
    text, markup = get_sync_cap_menu_text_and_markup()
    await message.reply_text(text, reply_markup=markup)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^🌐 Nguồn: (KKPhim|VSMov)$"))
async def reply_btn_switch_source_kb(client: Client, message: Message):
    """Bấm nút đổi nguồn API trên bàn phím Reply Keyboard"""
    curr = crawler.get_active_source()
    next_src = "vsmov" if curr == "phimapi" else "phimapi"
    db.set_crawler_source(next_src)
    src_title = SOURCE_LABELS.get(next_src, next_src.upper())
    await message.reply_text(
        f"🌐 <b>Đã chuyển nguồn API sang:</b> <code>{src_title}</code>",
        reply_markup=build_reply_keyboard()
    )


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^(📱 Menu Bảng điều khiển|📱 Menu)$"))
async def reply_btn_open_dashboard(client: Client, message: Message):
    """Bấm nút '📱 Menu Bảng điều khiển' trên bàn phím Reply Keyboard"""
    from modules.admin import HELP_TEXT
    await message.reply_text(HELP_TEXT, reply_markup=build_inline_menu_markup())


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^🔥 Phim mới$"))
async def reply_btn_latest_movies(client: Client, message: Message):
    """Bấm nút '🔥 Phim mới' trên bàn phím Reply Keyboard"""
    await cmd_latest_movies(client, message)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^(🔄 Tải: Tuần tự|⚡ Tải: Song song)$"))
async def reply_btn_toggle_concurrency(client: Client, message: Message):
    """Bấm nút đổi chế độ tải trên bàn phím Reply Keyboard"""
    new_val = db.toggle_concurrency_mode()
    label = "🔄 Tuần tự (1 job/lần)" if new_val == 1 else "⚡ Song song (2 job cùng lúc)"
    await message.reply_text(
        f"✅ <b>Đã chuyển chế độ tải sang:</b> <code>{label}</code>",
        reply_markup=build_reply_keyboard()
    )


@bot.on_callback_query(filters.regex(r"^menu_toggle_conc$"))
async def cb_menu_toggle_concurrency(client: Client, callback_query: CallbackQuery):
    """Bấm nút đổi chế độ tải từ Menu Inline (/menu)"""
    new_val = db.toggle_concurrency_mode()
    label = "🔄 Tuần tự (1 job)" if new_val == 1 else "⚡ Song song (2 job)"
    await callback_query.answer(f"✅ Đã đổi sang: {label}", show_alert=True)
    try:
        await callback_query.message.edit_reply_markup(reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_switch_src$"))
async def cb_menu_switch_source(client: Client, callback_query: CallbackQuery):
    """Bấm nút đổi nguồn phim từ Menu Inline (/menu)"""
    curr = crawler.get_active_source()
    sources = ["phimapi", "vsmov"]
    idx = sources.index(curr) if curr in sources else 0
    next_src = sources[(idx + 1) % len(sources)]
    db.set_crawler_source(next_src)
    src_title = SOURCE_LABELS.get(next_src, next_src.upper())
    await callback_query.answer(f"🌐 Đã chuyển nguồn sang: {src_title}", show_alert=True)
    try:
        await callback_query.message.edit_reply_markup(reply_markup=build_inline_menu_markup())
    except Exception:
        pass


@bot.on_callback_query(filters.regex(r"^menu_find_hint$"))
async def cb_menu_find_hint(client: Client, callback_query: CallbackQuery):
    """Bấm nút tìm phim từ Menu Inline Dashboard"""
    await callback_query.answer()
    await start_interactive_search(client, callback_query.message)


@bot.on_callback_query(filters.regex(r"^menu_latest_movies$"))
async def cb_menu_latest_movies(client: Client, callback_query: CallbackQuery):
    """Mở phim mới khi bấm từ /menu"""
    await callback_query.answer()
    await cmd_latest_movies(client, callback_query.message)


@bot.on_message(ALLOWED_GROUP_FILTER & filters.text & ~filters.forwarded, group=5)
async def handle_interactive_search_input(client: Client, message: Message):
    """Bắt tin nhắn text của người dùng đang trong chế độ tìm kiếm trực quan"""
    chat_id = message.chat.id
    now = time.time()
    if chat_id in WAITING_SEARCH_CHATS:
        if now - WAITING_SEARCH_CHATS[chat_id] > 180:
            WAITING_SEARCH_CHATS.pop(chat_id, None)
            return

        raw_text = (message.text or "").strip()
        # Bỏ qua nếu là lệnh bot hoặc nút Reply Keyboard
        if not raw_text or raw_text.startswith(("/", ".", "!", "🔍", "🔥", "🎛", "🔄", "🎬", "🎵", "🌐", "🚀", "👤", "📊", "📋", "🎯", "🧹", "📱", "🛑", "❓")):
            return

        WAITING_SEARCH_CHATS.pop(chat_id, None)
        status_msg = await message.reply_text(f"🔍 Đang quét kho phim tìm: <b>{html.escape(raw_text)}</b>...")
        try:
            items = await crawler.search_all_sources(raw_text)
            if not items:
                await status_msg.edit_text(
                    f"❌ Không tìm thấy phim nào khớp với từ khóa: <b>{html.escape(raw_text)}</b> trên các nguồn (KKPhim, VSMov).\n"
                    f"💡 <i>Gợi ý: Thử tìm bằng tên tiếng Anh hoặc từ khóa ngắn hơn.</i>"
                )
                asyncio.create_task(auto_delete_message(status_msg, 20))
                return

            buttons = []
            for item in items[:15]:
                name = item.get("name") or "Phim"
                year = item.get("year", "")
                slug = item.get("slug", "")
                src_key = item.get("source", "phimapi")
                src_tag = SOURCE_LABELS.get(src_key, src_key.upper())
                buttons.append([
                    InlineKeyboardButton(
                        f"🎬 [{src_tag}] {name} ({year})",
                        callback_data=f"kp_v:{slug[:36]}:{src_key[:7]}:0"
                    )
                ])
            buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])
            markup = InlineKeyboardMarkup(buttons)
            res_text = (
                f"🎬 <b>KẾT QUẢ TÌM KIẾM CHO:</b> <b>{html.escape(raw_text)}</b>\n"
                f"──────────────────────\n"
                f"👇 <i>Bấm vào phim bên dưới để xem chi tiết & chọn tập tải:</i>"
            )
            await status_msg.edit_text(res_text, reply_markup=markup)
        except Exception as e:
            logger.error(f"Lỗi tìm kiếm interactive: {e}")
            await status_msg.edit_text(f"⚠️ Lỗi tìm kiếm: {e}")


@bot.on_callback_query(filters.regex(r"^kp_back$"))
async def cb_crawler_back(client: Client, callback_query: CallbackQuery):
    """Quay lại danh sách chọn phim hoặc nguồn trước đó"""
    chat_id = callback_query.message.chat.id
    msg_id = callback_query.message.id
    cache_key = (chat_id, msg_id)
    cached = CRAWLER_BACK_CACHE.get(cache_key)

    if cached and cached.get("text") and cached.get("markup"):
        try:
            await callback_query.message.edit_text(
                cached["text"],
                reply_markup=cached["markup"]
            )
            await callback_query.answer("🔙 Đã quay lại danh sách chọn phim")
            return
        except errors.MessageNotModified:
            await callback_query.answer()
            return
        except Exception as e:
            logger.warning(f"Lỗi khi khôi phục danh sách phim: {e}")
            await callback_query.answer("⚠️ Không thể quay lại danh sách.", show_alert=True)
            return

    await callback_query.answer("⚠️ Danh sách trước đó đã hết hạn, vui lòng gõ /find để tìm lại!", show_alert=True)


@bot.on_callback_query(filters.regex(r"^kp_close$"))
async def cb_close_crawler(client: Client, callback_query: CallbackQuery):
    """Đóng bảng tìm kiếm phim và giải phóng bộ nhớ đệm"""
    chat_id = callback_query.message.chat.id
    msg_id = callback_query.message.id
    CRAWLER_BACK_CACHE.pop((chat_id, msg_id), None)
    await callback_query.answer()
    try:
        await callback_query.message.delete()
    except Exception:
        pass


# ==========================================================
# 8. STUDIO LỌC PHIM KẾT HỢP NÂNG CAO (/browse, /filter, /kho)
# ==========================================================

CF_SRC_MAP = {"kp": "phimapi", "vs": "vsmov"}
CF_SRC_REV = {"phimapi": "kp", "vsmov": "vs", "kkphim": "kp"}

CF_CAT_MAP = {
    "_": None, "all": None,
    "pb": "phim-bo", "pl": "phim-le", "hh": "hoat-hinh", "tv": "tv-shows"
}
CF_CAT_REV = {
    "phim-bo": "pb", "phimbo": "pb", "bo": "pb", "series": "pb", "pb": "pb",
    "phim-le": "pl", "phimle": "pl", "le": "pl", "single": "pl", "pl": "pl",
    "hoat-hinh": "hh", "hoathinh": "hh", "hh": "hh",
    "tv-shows": "tv", "tvshows": "tv", "tv": "tv", "shows": "tv", "show": "tv"
}

CF_GENRE_MAP = {
    "_": None, "all": None,
    "cotrang": "co-trang", "hanhdong": "hanh-dong", "tinhcam": "tinh-cam",
    "kiemhiep": "kiem-hiep", "vientuong": "vien-tuong", "kinhdi": "kinh-di",
    "tamly": "tam-ly", "haihuoc": "hai-huoc", "hocduong": "hoc-duong",
    "chieurap": "phim-chieu-rap", "hinhsu": "hinh-su", "anime": "anime",
    "chientranh": "chien-tranh", "phieuluu": "phieu-luu", "thanthoai": "than-thoai",
    "amnhac": "am-nhac", "giadinh": "gia-dinh"
}
CF_GENRE_REV = {
    "co-trang": "cotrang", "cotrang": "cotrang",
    "hanh-dong": "hanhdong", "hanhdong": "hanhdong", "action": "hanhdong",
    "tinh-cam": "tinhcam", "tinhcam": "tinhcam", "romance": "tinhcam",
    "kiem-hiep": "kiemhiep", "kiemhiep": "kiemhiep",
    "vien-tuong": "vientuong", "vientuong": "vientuong", "sci-fi": "vientuong",
    "kinh-di": "kinhdi", "kinhdi": "kinhdi", "horror": "kinhdi",
    "tam-ly": "tamly", "tamly": "tamly", "drama": "tamly",
    "hai-huoc": "haihuoc", "haihuoc": "haihuoc", "comedy": "haihuoc",
    "hoc-duong": "hocduong", "hocduong": "hocduong",
    "phim-chieu-rap": "chieurap", "chieu-rap": "chieurap", "chieurap": "chieurap",
    "hinh-su": "hinhsu", "hinhsu": "hinhsu", "crime": "hinhsu",
    "anime": "anime",
    "chien-tranh": "chientranh", "chientranh": "chientranh", "war": "chientranh",
    "phieu-luu": "phieuluu", "phieuluu": "phieuluu", "adventure": "phieuluu",
    "than-thoai": "thanthoai", "thanthoai": "thanthoai", "myth": "thanthoai",
    "am-nhac": "amnhac", "amnhac": "amnhac", "music": "amnhac",
    "gia-dinh": "giadinh", "giadinh": "giadinh", "family": "giadinh"
}

CF_COUNTRY_MAP = {
    "_": None, "all": None,
    "cn": "trung-quoc", "kr": "han-quoc", "us": "au-my", "jp": "nhat-ban",
    "th": "thai-lan", "vn": "viet-nam", "tw": "dai-loan", "in": "an-do",
    "hk": "hong-kong", "ph": "philippines"
}
CF_COUNTRY_REV = {
    "trung-quoc": "cn", "trungquoc": "cn", "cn": "cn", "china": "cn",
    "han-quoc": "kr", "hanquoc": "kr", "kr": "kr", "korea": "kr",
    "au-my": "us", "aumy": "us", "us": "us", "my": "us", "usa": "us",
    "nhat-ban": "jp", "nhatban": "jp", "jp": "jp", "japan": "jp",
    "thai-lan": "th", "thailan": "th", "th": "th", "thai": "th",
    "viet-nam": "vn", "vietnam": "vn", "vn": "vn",
    "dai-loan": "tw", "dailoan": "tw", "tw": "tw", "taiwan": "tw",
    "an-do": "in", "ando": "in", "in": "in", "india": "in",
    "hong-kong": "hk", "hongkong": "hk", "hk": "hk",
    "philippines": "ph", "ph": "ph"
}

CF_YEAR_LIST = ["2026", "2025", "2024", "2023", "2022", "2021", "2020", "2019", "2018"]

CF_CAT_NAMES = {
    None: "Tất cả loại", "phim-bo": "📺 Phim Bộ", "phim-le": "🎬 Phim Lẻ",
    "hoat-hinh": "🎨 Hoạt Hình", "tv-shows": "🎙 TV Shows"
}

CF_GENRE_NAMES = {
    None: "Tất cả thể loại", "co-trang": "⚔️ Cổ Trang", "hanh-dong": "💥 Hành Động",
    "tinh-cam": "❤️ Tình Cảm", "kiem-hiep": "🥋 Kiếm Hiệp", "vien-tuong": "🚀 Viễn Tưởng",
    "kinh-di": "👻 Kinh Dị", "tam-ly": "🧠 Tâm Lý", "hai-huoc": "😂 Hài Hước",
    "hoc-duong": "🏫 Học Đường", "phim-chieu-rap": "🍿 Chiếu Rạp", "hinh-su": "🕵️ Hình Sự",
    "anime": "🎌 Anime", "chien-tranh": "💣 Chiến Tranh", "phieu-luu": "🏕 Phiêu Lưu",
    "than-thoai": "⚡ Thần Thoại", "am-nhac": "🎵 Âm Nhạc", "gia-dinh": "👨‍👩‍👧 Gia Đình"
}

CF_COUNTRY_NAMES = {
    None: "Tất cả QG", "trung-quoc": "🇨🇳 Trung Quốc", "han-quoc": "🇰🇷 Hàn Quốc",
    "au-my": "🇺🇸 Âu Mỹ", "nhat-ban": "🇯🇵 Nhật Bản", "thai-lan": "🇹🇭 Thái Lan",
    "viet-nam": "🇻🇳 Việt Nam", "dai-loan": "🇹🇼 Đài Loan", "an-do": "🇮🇳 Ấn Độ",
    "hong-kong": "🇭🇰 Hồng Kông", "philippines": "🇵🇭 Philippines"
}

CF_SRC_NAMES = {
    "phimapi": "🌟 KKPhim (Khuyên dùng)",
    "vsmov": "🚀 VSMov (Đa chất lượng)"
}


def build_filter_studio_text(cat: str = "_", gen: str = "_", cou: str = "_", yr: str = "_", src: str = "kp") -> str:
    cat_slug = CF_CAT_MAP.get(cat)
    gen_slug = CF_GENRE_MAP.get(gen)
    cou_slug = CF_COUNTRY_MAP.get(cou)
    yr_val = yr if yr not in ("_", "all") else None
    src_slug = CF_SRC_MAP.get(src, "phimapi")

    cat_badge = CF_CAT_NAMES.get(cat_slug, "Tất cả loại")
    gen_badge = CF_GENRE_NAMES.get(gen_slug, "Tất cả thể loại")
    cou_badge = CF_COUNTRY_NAMES.get(cou_slug, "Tất cả quốc gia")
    yr_badge = f"Năm {yr_val}" if yr_val else "Tất cả các năm"
    src_badge = CF_SRC_NAMES.get(src_slug, "KKPhim")

    return (
        f"🌐 <b>BỘ LỌC PHIM KẾT HỢP ĐA TIÊU CHÍ (REAL MOVIE FILTER)</b>\n"
        f"──────────────────────\n"
        f"📡 <b>Nguồn:</b> <code>{src_badge}</code>\n"
        f"📂 <b>Loại phim:</b> <b>{cat_badge}</b>\n"
        f"🎭 <b>Thể loại:</b> <b>{gen_badge}</b>\n"
        f"🌏 <b>Quốc gia:</b> <b>{cou_badge}</b>\n"
        f"📅 <b>Năm phát hành:</b> <b>{yr_badge}</b>\n"
        f"──────────────────────\n"
        f"✨ <i>Bấm các nút bên dưới để tùy chọn tiêu chí kết hợp, sau đó bấm <b>🔍 LỌC & TÌM PHIM NGAY</b>!</i>\n"
        f"💡 <i>Gõ nhanh: <code>/browse 2024 trung-quoc co-trang phim-bo</code></i>"
    )


def build_filter_studio_markup(cat: str = "_", gen: str = "_", cou: str = "_", yr: str = "_", src: str = "kp") -> InlineKeyboardMarkup:
    cat_slug = CF_CAT_MAP.get(cat)
    gen_slug = CF_GENRE_MAP.get(gen)
    cou_slug = CF_COUNTRY_MAP.get(cou)
    yr_val = yr if yr not in ("_", "all") else None
    src_slug = CF_SRC_MAP.get(src, "phimapi")

    cat_badge = CF_CAT_NAMES.get(cat_slug, "Tất cả")
    gen_badge = CF_GENRE_NAMES.get(gen_slug, "Tất cả")
    cou_badge = CF_COUNTRY_NAMES.get(cou_slug, "Tất cả")
    yr_badge = f"📅 {yr_val}" if yr_val else "📅 Tất cả năm"
    src_badge = CF_SRC_NAMES.get(src_slug, "KKPhim")

    row_pick1 = [
        InlineKeyboardButton(f"📂 {cat_badge[:11]} ▾", callback_data=f"kp_cf_p:cat:{cat}:{gen}:{cou}:{yr}:{src}"),
        InlineKeyboardButton(f"🎭 {gen_badge[:11]} ▾", callback_data=f"kp_cf_p:gen:{cat}:{gen}:{cou}:{yr}:{src}")
    ]
    row_pick2 = [
        InlineKeyboardButton(f"🌏 {cou_badge[:11]} ▾", callback_data=f"kp_cf_p:cou:{cat}:{gen}:{cou}:{yr}:{src}"),
        InlineKeyboardButton(f"{yr_badge} ▾", callback_data=f"kp_cf_p:yr:{cat}:{gen}:{cou}:{yr}:{src}")
    ]
    row_src = [
        InlineKeyboardButton(f"📡 Nguồn: {src_badge}", callback_data=f"kp_cf_p:src:{cat}:{gen}:{cou}:{yr}:{src}")
    ]
    row_go = [
        InlineKeyboardButton("🔍 LỌC & TÌM PHIM NGAY", callback_data=f"kp_cf_go:{cat}:{gen}:{cou}:{yr}:1:{src}")
    ]
    row_bottom = [
        InlineKeyboardButton("🔄 Đặt lại", callback_data=f"kp_cf_rst:{src}"),
        InlineKeyboardButton("❌ Đóng", callback_data="kp_close")
    ]
    return InlineKeyboardMarkup([row_pick1, row_pick2, row_src, row_go, row_bottom])


def build_filter_picker_markup(pick_type: str, cat: str, gen: str, cou: str, yr: str, src: str) -> tuple:
    title = ""
    buttons = []
    back_cb = f"kp_cf_m:{cat}:{gen}:{cou}:{yr}:{src}"

    if pick_type == "cat":
        title = "📂 <b>CHỌN LOẠI PHIM:</b>"
        all_chk = "✅ " if cat in ("_", "all") else ""
        buttons.append([InlineKeyboardButton(f"{all_chk}Tất cả loại", callback_data=f"kp_cf_s:cat:_:{cat}:{gen}:{cou}:{yr}:{src}")])
        buttons.append([
            InlineKeyboardButton(f"{'✅ ' if cat=='pb' else ''}📺 Phim Bộ", callback_data=f"kp_cf_s:cat:pb:{cat}:{gen}:{cou}:{yr}:{src}"),
            InlineKeyboardButton(f"{'✅ ' if cat=='pl' else ''}🎬 Phim Lẻ", callback_data=f"kp_cf_s:cat:pl:{cat}:{gen}:{cou}:{yr}:{src}")
        ])
        buttons.append([
            InlineKeyboardButton(f"{'✅ ' if cat=='hh' else ''}🎨 Hoạt Hình", callback_data=f"kp_cf_s:cat:hh:{cat}:{gen}:{cou}:{yr}:{src}"),
            InlineKeyboardButton(f"{'✅ ' if cat=='tv' else ''}🎙 TV Shows", callback_data=f"kp_cf_s:cat:tv:{cat}:{gen}:{cou}:{yr}:{src}")
        ])

    elif pick_type == "gen":
        title = "🎭 <b>CHỌN THỂ LOẠI PHIM:</b>"
        all_chk = "✅ " if gen in ("_", "all") else ""
        buttons.append([InlineKeyboardButton(f"{all_chk}Tất cả thể loại", callback_data=f"kp_cf_s:gen:_:{cat}:{gen}:{cou}:{yr}:{src}")])
        gen_list = [
            ("cotrang", "⚔️ Cổ Trang"), ("hanhdong", "💥 Hành Động"),
            ("tinhcam", "❤️ Tình Cảm"), ("kiemhiep", "🥋 Kiếm Hiệp"),
            ("vientuong", "🚀 Viễn Tưởng"), ("kinhdi", "👻 Kinh Dị"),
            ("tamly", "🧠 Tâm Lý"), ("haihuoc", "😂 Hài Hước"),
            ("hocduong", "🏫 Học Đường"), ("chieurap", "🍿 Chiếu Rạp"),
            ("hinhsu", "🕵️ Hình Sự"), ("anime", "🎌 Anime"),
            ("chientranh", "💣 Chiến Tranh"), ("phieuluu", "🏕 Phiêu Lưu")
        ]
        for i in range(0, len(gen_list), 2):
            pair = gen_list[i:i+2]
            row = []
            for g_code, g_lbl in pair:
                chk = "✅ " if gen == g_code else ""
                row.append(InlineKeyboardButton(f"{chk}{g_lbl}", callback_data=f"kp_cf_s:gen:{g_code}:{cat}:{gen}:{cou}:{yr}:{src}"))
            buttons.append(row)

    elif pick_type == "cou":
        title = "🌏 <b>CHỌN QUỐC GIA:</b>"
        all_chk = "✅ " if cou in ("_", "all") else ""
        buttons.append([InlineKeyboardButton(f"{all_chk}Tất cả quốc gia", callback_data=f"kp_cf_s:cou:_:{cat}:{gen}:{cou}:{yr}:{src}")])
        cou_list = [
            ("cn", "🇨🇳 Trung Quốc"), ("kr", "🇰🇷 Hàn Quốc"),
            ("us", "🇺🇸 Âu Mỹ"), ("jp", "🇯🇵 Nhật Bản"),
            ("th", "🇹🇭 Thái Lan"), ("vn", "🇻🇳 Việt Nam"),
            ("tw", "🇹🇼 Đài Loan"), ("in", "🇮🇳 Ấn Độ"),
            ("hk", "🇭🇰 Hồng Kông"), ("ph", "🇵🇭 Philippines")
        ]
        for i in range(0, len(cou_list), 2):
            pair = cou_list[i:i+2]
            row = []
            for c_code, c_lbl in pair:
                chk = "✅ " if cou == c_code else ""
                row.append(InlineKeyboardButton(f"{chk}{c_lbl}", callback_data=f"kp_cf_s:cou:{c_code}:{cat}:{gen}:{cou}:{yr}:{src}"))
            buttons.append(row)

    elif pick_type == "yr":
        title = "📅 <b>CHỌN NĂM PHÁT HÀNH:</b>"
        all_chk = "✅ " if yr in ("_", "all") else ""
        buttons.append([InlineKeyboardButton(f"{all_chk}Tất cả các năm", callback_data=f"kp_cf_s:yr:_:{cat}:{gen}:{cou}:{yr}:{src}")])
        y_rows = [
            ["2026", "2025", "2024"],
            ["2023", "2022", "2021"],
            ["2020", "2019", "2018"]
        ]
        for yr_row in y_rows:
            r = []
            for y in yr_row:
                chk = "✅ " if yr == y else ""
                r.append(InlineKeyboardButton(f"{chk}{y}", callback_data=f"kp_cf_s:yr:{y}:{cat}:{gen}:{cou}:{yr}:{src}"))
            buttons.append(r)

    elif pick_type == "src":
        title = "📡 <b>CHỌN NGUỒN PHIM API:</b>"
        buttons.append([
            InlineKeyboardButton(f"{'✅ ' if src=='kp' else ''}🌟 KKPhim (Khuyên dùng)", callback_data=f"kp_cf_s:src:kp:{cat}:{gen}:{cou}:{yr}:{src}")
        ])
        buttons.append([
            InlineKeyboardButton(f"{'✅ ' if src=='vs' else ''}🚀 VSMov (Đa chất lượng)", callback_data=f"kp_cf_s:src:vs:{cat}:{gen}:{cou}:{yr}:{src}")
        ])

    buttons.append([InlineKeyboardButton("🔙 Quay lại bộ lọc", callback_data=back_cb)])
    return title, InlineKeyboardMarkup(buttons)


def parse_browse_tokens(args_str: str) -> tuple:
    tokens = [t.lower().strip() for t in args_str.split() if t.strip()]
    cat_code = "_"
    gen_code = "_"
    cou_code = "_"
    yr_code = "_"
    active_src = crawler.get_active_source()
    src_code = CF_SRC_REV.get(active_src, "kp")

    for t in tokens:
        if t.startswith(("nam:", "year:", "y:")):
            val = t.split(":", 1)[1].strip()
            if val.isdigit(): yr_code = val
            continue
        elif t.startswith(("qg:", "country:", "c:")):
            val = t.split(":", 1)[1].strip()
            if val in CF_COUNTRY_MAP: cou_code = val
            elif val in CF_COUNTRY_REV: cou_code = CF_COUNTRY_REV[val]
            continue
        elif t.startswith(("tl:", "genre:", "theloai:", "g:")):
            val = t.split(":", 1)[1].strip()
            if val in CF_GENRE_MAP: gen_code = val
            elif val in CF_GENRE_REV: gen_code = CF_GENRE_REV[val]
            continue
        elif t.startswith(("ds:", "loai:", "cat:", "category:")):
            val = t.split(":", 1)[1].strip()
            if val in CF_CAT_MAP: cat_code = val
            elif val in CF_CAT_REV: cat_code = CF_CAT_REV[val]
            continue
        elif t.startswith(("src:", "nguon:", "source:")):
            val = t.split(":", 1)[1].strip()
            if val in CF_SRC_MAP: src_code = val
            elif val in CF_SRC_REV: src_code = CF_SRC_REV[val]
            continue

        if t.isdigit() and 1980 <= int(t) <= 2030: yr_code = t
        elif t in CF_COUNTRY_MAP: cou_code = t
        elif t in CF_COUNTRY_REV: cou_code = CF_COUNTRY_REV[t]
        elif t in CF_CAT_MAP: cat_code = t
        elif t in CF_CAT_REV: cat_code = CF_CAT_REV[t]
        elif t in CF_GENRE_MAP: gen_code = t
        elif t in CF_GENRE_REV: gen_code = CF_GENRE_REV[t]
        elif t in CF_SRC_MAP: src_code = t
        elif t in CF_SRC_REV: src_code = CF_SRC_REV[t]

    return cat_code, gen_code, cou_code, yr_code, src_code


def build_browse_home_markup(active_src: str = "phimapi") -> InlineKeyboardMarkup:
    """Tạo bảng menu Studio lọc phim kết hợp"""
    src_code = CF_SRC_REV.get(active_src, "kp")
    return build_filter_studio_markup("_", "_", "_", "_", src_code)


BROWSE_COMMANDS = ["browse", "kho", "khampha", "kho_phim", "filter"]


@bot.on_message((filters.command(BROWSE_COMMANDS) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_browse_movies(client: Client, message: Message):
    """Mở Studio lọc phim kết hợp hoặc lọc nhanh theo lệnh"""
    text_content = getattr(message, "text", "") or ""
    parts = text_content.split(maxsplit=1)
    active_src = crawler.get_active_source()
    src_code = CF_SRC_REV.get(active_src, "kp")

    if len(parts) > 1 and parts[1].strip():
        cat_c, gen_c, cou_c, yr_c, s_c = parse_browse_tokens(parts[1])
        if s_c:
            src_code = s_c

        if any(x != "_" for x in (cat_c, gen_c, cou_c, yr_c)):
            cat_slug = CF_CAT_MAP.get(cat_c)
            gen_slug = CF_GENRE_MAP.get(gen_c)
            cou_slug = CF_COUNTRY_MAP.get(cou_c)
            yr_val = yr_c if yr_c not in ("_", "all") else None
            src_slug = CF_SRC_MAP.get(src_code, "phimapi")
            src_tag = SOURCE_LABELS.get(src_slug, src_slug.upper())

            wait_msg = await message.reply_text("🔍 Đang lọc phim theo tiêu chí kết hợp...")
            res = await crawler.filter_movies(
                category=cat_slug,
                country=cou_slug,
                year=yr_val,
                genre=gen_slug,
                page=1,
                source=src_slug
            )
            items = res.get("items", [])
            total_pages = res.get("total_pages", 1)
            total_items = res.get("total_items", len(items))

            if not items:
                await wait_msg.edit_text(
                    f"❌ Không tìm thấy phim nào khớp với bộ lọc!\n\n"
                    f"💡 <i>Bạn hãy mở Studio lọc phim bằng cách gõ <code>/browse</code> để tùy chọn trực quan hơn.</i>",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("⚙️ Mở Studio Lọc Phim", callback_data=f"kp_cf_m:{cat_c}:{gen_c}:{cou_c}:{yr_c}:{src_code}")
                    ]])
                )
                return

            buttons = []
            for it in items[:10]:
                name = it.get("name") or "Phim"
                year = it.get("year", "")
                slug = it.get("slug", "")
                label = f"🎬 [{src_tag}] {name} ({year})" if year else f"🎬 [{src_tag}] {name}"
                buttons.append([InlineKeyboardButton(label[:45], callback_data=f"kp_v:{slug[:36]}:{src_slug[:7]}:0")])

            nav_row = []
            if total_pages > 1:
                nav_row.append(InlineKeyboardButton("📄 1/" + str(total_pages), callback_data="kp_noop"))
                nav_row.append(InlineKeyboardButton("Trang sau ▶️", callback_data=f"kp_cf_go:{cat_c}:{gen_c}:{cou_c}:{yr_c}:2:{src_code}"))
                buttons.append(nav_row)

            buttons.append([
                InlineKeyboardButton(f"📥 Kéo toàn bộ {len(items)} phim trang 1 về Tele", callback_data=f"kp_cf_pull:{cat_c}:{gen_c}:{cou_c}:{yr_c}:1:{src_code}")
            ])
            buttons.append([
                InlineKeyboardButton("⚙️ Chỉnh sửa bộ lọc", callback_data=f"kp_cf_m:{cat_c}:{gen_c}:{cou_c}:{yr_c}:{src_code}"),
                InlineKeyboardButton("❌ Đóng", callback_data="kp_close")
            ])

            summary_parts = []
            if cat_slug: summary_parts.append(f"Loại: <b>{CF_CAT_NAMES.get(cat_slug)}</b>")
            if gen_slug: summary_parts.append(f"Thể loại: <b>{CF_GENRE_NAMES.get(gen_slug)}</b>")
            if cou_slug: summary_parts.append(f"QG: <b>{CF_COUNTRY_NAMES.get(cou_slug)}</b>")
            if yr_val: summary_parts.append(f"Năm: <b>{yr_val}</b>")
            filter_desc = " | ".join(summary_parts) if summary_parts else "Tất cả phim"

            text_content = (
                f"🌐 <b>KẾT QUẢ LỌC PHIM KẾT HỢP</b> (Trang 1/{total_pages})\n"
                f"──────────────────────\n"
                f"🎯 <b>Bộ lọc:</b> {filter_desc}\n"
                f"📡 <b>Nguồn:</b> {src_tag} | <b>Tổng cộng:</b> {total_items} phim\n"
                f"──────────────────────\n"
                f"👇 <i>Chọn phim để xem tập & tải, hoặc bấm nút dưới để kéo cả trang về Telegram Cloud:</i>"
            )
            await wait_msg.edit_text(text_content, reply_markup=InlineKeyboardMarkup(buttons))
            return

    text = build_filter_studio_text("_", "_", "_", "_", src_code)
    markup = build_filter_studio_markup("_", "_", "_", "_", src_code)
    await message.reply_text(text, reply_markup=markup)


@user.on_message((filters.me | filters.outgoing) & filters.command(BROWSE_COMMANDS, prefixes=["/", "."]))
async def user_cmd_browse_movies(client: Client, message: Message):
    raw_text = getattr(message, "text", "") or ""
    if message.chat.id in CONTROL_CHATS and raw_text.startswith("/"):
        return
    await cmd_browse_movies(client, message)


@bot.on_callback_query(filters.regex(r"^kp_cf_m:([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z]+)$"))
async def cb_cf_menu(client: Client, callback_query: CallbackQuery):
    cat, gen, cou, yr, src = callback_query.matches[0].groups()
    text = build_filter_studio_text(cat, gen, cou, yr, src)
    markup = build_filter_studio_markup(cat, gen, cou, yr, src)
    await callback_query.answer()
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_cf_p:([a-z]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z]+)$"))
async def cb_cf_picker(client: Client, callback_query: CallbackQuery):
    pick_type, cat, gen, cou, yr, src = callback_query.matches[0].groups()
    title, markup = build_filter_picker_markup(pick_type, cat, gen, cou, yr, src)
    await callback_query.answer()
    try:
        await callback_query.message.edit_text(title, reply_markup=markup)
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_cf_s:([a-z]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z]+)$"))
async def cb_cf_set(client: Client, callback_query: CallbackQuery):
    pick_type, new_val, cat, gen, cou, yr, src = callback_query.matches[0].groups()
    if pick_type == "cat":
        cat = new_val
    elif pick_type == "gen":
        gen = new_val
    elif pick_type == "cou":
        cou = new_val
    elif pick_type == "yr":
        yr = new_val
    elif pick_type == "src":
        src = new_val
        db.set_crawler_source(CF_SRC_MAP.get(src, "phimapi"))

    await callback_query.answer("✅ Đã cập nhật tiêu chí!")
    text = build_filter_studio_text(cat, gen, cou, yr, src)
    markup = build_filter_studio_markup(cat, gen, cou, yr, src)
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_cf_rst:([a-z]+)$"))
async def cb_cf_reset(client: Client, callback_query: CallbackQuery):
    src = callback_query.matches[0].group(1)
    await callback_query.answer("🔄 Đã đặt lại toàn bộ tiêu chí!")
    text = build_filter_studio_text("_", "_", "_", "_", src)
    markup = build_filter_studio_markup("_", "_", "_", "_", src)
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_cf_go:([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):(\d+):([a-z]+)$"))
async def cb_cf_go(client: Client, callback_query: CallbackQuery):
    cat, gen, cou, yr, pg_str, src = callback_query.matches[0].groups()
    page = int(pg_str)
    await callback_query.answer("Đang lọc phim kết hợp...")

    cat_slug = CF_CAT_MAP.get(cat)
    gen_slug = CF_GENRE_MAP.get(gen)
    cou_slug = CF_COUNTRY_MAP.get(cou)
    yr_val = yr if yr not in ("_", "all") else None
    src_slug = CF_SRC_MAP.get(src, "phimapi")
    src_tag = SOURCE_LABELS.get(src_slug, src_slug.upper())

    res = await crawler.filter_movies(
        category=cat_slug,
        country=cou_slug,
        year=yr_val,
        genre=gen_slug,
        page=page,
        source=src_slug
    )

    items = res.get("items", [])
    total_pages = res.get("total_pages", 1)
    cur_p = res.get("current_page", page)
    total_items = res.get("total_items", len(items))

    if not items:
        await callback_query.answer("❌ Không tìm thấy phim nào khớp với bộ lọc kết hợp này!", show_alert=True)
        return

    buttons = []
    for it in items[:10]:
        name = it.get("name") or "Phim"
        year = it.get("year", "")
        slug = it.get("slug", "")
        label = f"🎬 [{src_tag}] {name} ({year})" if year else f"🎬 [{src_tag}] {name}"
        cb_data = f"kp_v:{slug[:36]}:{src_slug[:7]}:0"
        buttons.append([InlineKeyboardButton(label[:45], callback_data=cb_data)])

    nav_row = []
    if cur_p > 1:
        nav_row.append(InlineKeyboardButton("◀️ Trang trước", callback_data=f"kp_cf_go:{cat}:{gen}:{cou}:{yr}:{cur_p - 1}:{src}"))
    nav_row.append(InlineKeyboardButton(f"📄 {cur_p}/{total_pages}", callback_data="kp_noop"))
    if cur_p < total_pages:
        nav_row.append(InlineKeyboardButton("Trang sau ▶️", callback_data=f"kp_cf_go:{cat}:{gen}:{cou}:{yr}:{cur_p + 1}:{src}"))
    if nav_row:
        buttons.append(nav_row)

    buttons.append([
        InlineKeyboardButton(f"📥 Kéo toàn bộ {len(items)} phim trang {cur_p} về Tele", callback_data=f"kp_cf_pull:{cat}:{gen}:{cou}:{yr}:{cur_p}:{src}")
    ])

    buttons.append([
        InlineKeyboardButton("⚙️ Chỉnh sửa bộ lọc", callback_data=f"kp_cf_m:{cat}:{gen}:{cou}:{yr}:{src}"),
        InlineKeyboardButton("❌ Đóng", callback_data="kp_close")
    ])

    summary_parts = []
    if cat_slug: summary_parts.append(f"Loại: <b>{CF_CAT_NAMES.get(cat_slug)}</b>")
    if gen_slug: summary_parts.append(f"Thể loại: <b>{CF_GENRE_NAMES.get(gen_slug)}</b>")
    if cou_slug: summary_parts.append(f"QG: <b>{CF_COUNTRY_NAMES.get(cou_slug)}</b>")
    if yr_val: summary_parts.append(f"Năm: <b>{yr_val}</b>")
    filter_desc = " | ".join(summary_parts) if summary_parts else "Tất cả phim"

    text_content = (
        f"🌐 <b>KẾT QUẢ LỌC PHIM KẾT HỢP</b> (Trang {cur_p}/{total_pages})\n"
        f"──────────────────────\n"
        f"🎯 <b>Bộ lọc:</b> {filter_desc}\n"
        f"📡 <b>Nguồn:</b> {src_tag} | <b>Tổng cộng:</b> {total_items} phim\n"
        f"──────────────────────\n"
        f"👇 <i>Chọn phim để xem tập & tải, hoặc bấm nút dưới để kéo cả trang về Telegram Cloud:</i>"
    )

    try:
        await callback_query.message.edit_text(text_content, reply_markup=InlineKeyboardMarkup(buttons))
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_cf_pull:([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):([a-z0-9_]+):(\d+):([a-z]+)$"))
async def cb_cf_pull(client: Client, callback_query: CallbackQuery):
    cat, gen, cou, yr, pg_str, src = callback_query.matches[0].groups()
    page = int(pg_str)
    await callback_query.answer(f"Đang tiến hành kéo các phim trên trang {page}...")

    cat_slug = CF_CAT_MAP.get(cat)
    gen_slug = CF_GENRE_MAP.get(gen)
    cou_slug = CF_COUNTRY_MAP.get(cou)
    yr_val = yr if yr not in ("_", "all") else None
    src_slug = CF_SRC_MAP.get(src, "phimapi")

    res = await crawler.filter_movies(
        category=cat_slug,
        country=cou_slug,
        year=yr_val,
        genre=gen_slug,
        page=page,
        source=src_slug
    )

    items = res.get("items", [])
    if not items:
        await callback_query.message.reply_text("❌ Không có phim nào trên trang này.")
        return

    status_msg = await callback_query.message.reply_text(f"⏳ Đang quét và nạp {len(items)} phim trên trang {page} vào hàng đợi...")
    total_added = 0
    total_skipped = 0

    for idx, it in enumerate(items, start=1):
        slug = it.get("slug")
        if not slug:
            continue
        try:
            b_res = await queue_episodes_batch(
                client=client,
                message=status_msg,
                slug=slug,
                source=src_slug,
                server_idx=0,
                ep_numbers=None,
                mode="seq",
                force=False,
                desired_quality="1080"
            )
            if b_res.get("success"):
                total_added += b_res.get("added", 0)
                total_skipped += b_res.get("skipped", 0)
        except Exception as e:
            logger.warning(f"Lỗi kéo phim {slug}: {e}")

        if idx % 3 == 0 or idx == len(items):
            try:
                await status_msg.edit_text(
                    f"⏳ <b>Đang nạp phim vào hàng đợi ({idx}/{len(items)} phim)...</b>\n"
                    f"✅ Đã thêm: <b>{total_added} tập</b> | ⏭ Đã bỏ qua: <b>{total_skipped} tập</b> (đã tải)"
                )
            except Exception:
                pass

    await status_msg.edit_text(
        f"🚀 <b>HOÀN TẤT KÉO PHIM TRANG {page}!</b>\n"
        f"──────────────────────\n"
        f"🎬 <b>Tổng số phim xử lý:</b> <code>{len(items)}</code>\n"
        f"✅ <b>Tập mới được đưa vào queue:</b> <code>{total_added}</code>\n"
        f"⏭ <b>Tập bỏ qua do trùng lặp:</b> <code>{total_skipped}</code>\n"
        f"📋 Dùng lệnh <code>/queue</code> để theo dõi tiến trình tải & upload."
    )


@bot.on_callback_query(filters.regex(r"^kp_bsrc:([a-z]+)"))
async def cb_browse_switch_source(client: Client, callback_query: CallbackQuery):
    """Chuyển đổi nguồn phim trực tiếp trong menu khám phá"""
    new_src = callback_query.matches[0].group(1)
    db.set_crawler_source(new_src)
    src_title = SOURCE_LABELS.get(new_src, new_src.upper())
    src_code = CF_SRC_REV.get(new_src, "kp")
    await callback_query.answer(f"🌐 Nguồn: {src_title}")
    text = build_filter_studio_text("_", "_", "_", "_", src_code)
    markup = build_filter_studio_markup("_", "_", "_", "_", src_code)
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_b_home:([a-z]+)"))
async def cb_browse_home(client: Client, callback_query: CallbackQuery):
    """Quay lại bảng chọn bộ lọc khám phá"""
    src = callback_query.matches[0].group(1)
    src_code = CF_SRC_REV.get(src, "kp")
    await callback_query.answer()
    text = build_filter_studio_text("_", "_", "_", "_", src_code)
    markup = build_filter_studio_markup("_", "_", "_", "_", src_code)
    try:
        await callback_query.message.edit_text(text, reply_markup=markup)
    except Exception:
        pass
        pass


@bot.on_callback_query(filters.regex(r"^kp_b:([a-z]+):([a-z0-9\-]+):(\d+):([a-z]+)"))
async def cb_browse_filter(client: Client, callback_query: CallbackQuery):
    """Hiển thị danh sách phim theo bộ lọc API với phân trang mượt mà"""
    f_type = callback_query.matches[0].group(1)
    f_val = callback_query.matches[0].group(2)
    page = int(callback_query.matches[0].group(3))
    source = callback_query.matches[0].group(4)

    await callback_query.answer("Đang tải danh sách phim...")

    # Gọi API tương ứng
    filter_label = f_val
    if f_type in ("ds", "danh-sach"):
        res = await crawler.filter_movies(category=f_val, page=page, source=source)
        filter_label = CATEGORIES.get(f_val, f_val)
    elif f_type in ("qg", "quoc-gia"):
        res = await crawler.filter_movies(country=f_val, page=page, source=source)
        filter_label = COUNTRIES.get(f_val, f_val)
    elif f_type in ("nam", "year"):
        res = await crawler.filter_movies(year=f_val, page=page, source=source)
        filter_label = f"Năm {f_val}"
    elif f_type in ("tl", "the-loai"):
        res = await crawler.filter_movies(genre=f_val, page=page, source=source)
        filter_label = GENRES.get(f_val, f_val)
    else:
        res = await crawler.filter_movies(page=page, source=source)

    items = res.get("items", [])
    total_pages = res.get("total_pages", 1)
    cur_p = res.get("current_page", page)
    total_items = res.get("total_items", len(items))
    src_title = SOURCE_LABELS.get(source, source.upper())

    if not items:
        await callback_query.answer("❌ Không tìm thấy phim nào trong mục này.", show_alert=True)
        return

    buttons = []
    for it in items[:10]:
        name = it.get("name") or "Phim"
        year = it.get("year", "")
        slug = it.get("slug", "")
        q_label = it.get("quality", "HD")
        label = f"🎬 [{src_title}] {name} ({year})" if year else f"🎬 [{src_title}] {name}"
        cb_data = f"kp_v:{slug[:36]}:{source[:7]}:0"
        buttons.append([InlineKeyboardButton(label[:45], callback_data=cb_data)])

    # Nút phân trang
    nav_row = []
    if cur_p > 1:
        nav_row.append(InlineKeyboardButton("◀️ Trang trước", callback_data=f"kp_b:{f_type}:{f_val}:{cur_p - 1}:{source}"))
    nav_row.append(InlineKeyboardButton(f"📄 {cur_p}/{total_pages}", callback_data="kp_noop"))
    if cur_p < total_pages:
        nav_row.append(InlineKeyboardButton("Trang sau ▶️", callback_data=f"kp_b:{f_type}:{f_val}:{cur_p + 1}:{source}"))
    if nav_row:
        buttons.append(nav_row)

    # Nút kéo toàn bộ trang về Cloud Tele
    buttons.append([
        InlineKeyboardButton(f"📥 Kéo toàn bộ {len(items)} phim trang {cur_p} về Tele", callback_data=f"kp_pull_pg:{f_type}:{f_val}:{cur_p}:{source}")
    ])

    buttons.append([
        InlineKeyboardButton("🔙 Chọn bộ lọc khác", callback_data=f"kp_b_home:{source}"),
        InlineKeyboardButton("❌ Đóng", callback_data="kp_close")
    ])

    markup = InlineKeyboardMarkup(buttons)
    text_content = (
        f"🌐 <b>KHO PHIM: {filter_label.upper()}</b> (Trang {cur_p}/{total_pages})\n"
        f"📡 <b>Nguồn:</b> {src_title} | <b>Tổng cộng:</b> {total_items} phim\n"
        f"──────────────────────\n"
        f"👇 <i>Chọn phim để xem tập & tải, hoặc bấm nút dưới để kéo cả trang về Telegram Cloud:</i>"
    )

    try:
        await callback_query.message.edit_text(text_content, reply_markup=markup)
    except errors.MessageNotModified:
        pass


@bot.on_callback_query(filters.regex(r"^kp_noop$"))
async def cb_noop(client: Client, callback_query: CallbackQuery):
    await callback_query.answer()


@bot.on_callback_query(filters.regex(r"^kp_pull_pg:([a-z]+):([a-z0-9\-]+):(\d+):([a-z]+)"))
async def cb_pull_page(client: Client, callback_query: CallbackQuery):
    """Kéo toàn bộ phim trên 1 trang về Telegram Cloud với cơ chế chống trùng lặp"""
    f_type = callback_query.matches[0].group(1)
    f_val = callback_query.matches[0].group(2)
    page = int(callback_query.matches[0].group(3))
    source = callback_query.matches[0].group(4)

    await callback_query.answer(f"Đang tiến hành kéo các phim trên trang {page}...")

    if f_type in ("ds", "danh-sach"):
        res = await crawler.filter_movies(category=f_val, page=page, source=source)
    elif f_type in ("qg", "quoc-gia"):
        res = await crawler.filter_movies(country=f_val, page=page, source=source)
    elif f_type in ("nam", "year"):
        res = await crawler.filter_movies(year=f_val, page=page, source=source)
    elif f_type in ("tl", "the-loai"):
        res = await crawler.filter_movies(genre=f_val, page=page, source=source)
    else:
        res = await crawler.filter_movies(page=page, source=source)

    items = res.get("items", [])
    if not items:
        await callback_query.message.reply_text("❌ Không có phim nào trên trang này.")
        return

    status_msg = await callback_query.message.reply_text(f"⏳ Đang quét và nạp {len(items)} phim trên trang {page} vào hàng đợi...")
    total_added = 0
    total_skipped = 0

    for it in items:
        slug = it.get("slug")
        if not slug:
            continue
        q_res = await queue_episodes_batch(
            client=client,
            message=callback_query.message,
            slug=slug,
            source=source,
            server_idx=0,
            ep_numbers=None,
            mode="seq",
            force=False
        )
        if q_res.get("success"):
            total_added += q_res.get("added", 0)
            total_skipped += q_res.get("skipped", 0)
        await asyncio.sleep(0.3)

    await status_msg.edit_text(
        f"✅ <b>Đã quét xong {len(items)} phim trên trang {page}!</b>\n"
        f"📥 <b>Tập phim mới nạp vào queue:</b> <code>{total_added} tập</code>\n"
        f"🛡 <b>Tập đã có sẵn (bỏ qua):</b> <code>{total_skipped} tập</code>\n"
        f"🚀 <i>Các tập sẽ tự động tải tuần tự về Topic Movie 317.</i>"
    )


# ==========================================================
# 9. KÉO PHIM HÀNG LOẠT TỪ API VỀ CLOUD TELE (/crawl_pull, /keophim)
# ==========================================================

async def _run_batch_pull_worker(client: Client, message: Message, filter_type: str, filter_val: str,
                                page_start: int, page_end: int, source: str = "phimapi"):
    """Worker chạy ngầm quét API và nạp hàng loạt phim vào hàng đợi"""
    ACTIVE_BATCH_PULL["running"] = True
    ACTIVE_BATCH_PULL["cancel"] = False

    status_msg = await message.reply_text(
        f"🚀 <b>BẮT ĐẦU KÉO PHIM HÀNG LOẠT VỀ TELEGRAM CLOUD</b>\n"
        f"──────────────────────\n"
        f"📌 <b>Bộ lọc:</b> <code>{filter_type} = {filter_val}</code> | <b>Nguồn:</b> {source.upper()}\n"
        f"📄 <b>Trang quét:</b> Từ trang <b>{page_start}</b> đến <b>{page_end}</b>\n"
        f"🛡 <b>Chống trùng lặp:</b> Đang bật (tự động bỏ qua các tập đã tải)\n"
        f"🛑 Gõ <code>/crawl_pull cancel</code> bất cứ lúc nào để dừng."
    )

    total_movies = 0
    total_added_eps = 0
    total_skipped_eps = 0

    try:
        for p in range(page_start, page_end + 1):
            if ACTIVE_BATCH_PULL["cancel"]:
                break

            if filter_type in ("quoc-gia", "qg"):
                res = await crawler.filter_movies(country=filter_val, page=p, source=source)
            elif filter_type in ("nam", "year"):
                res = await crawler.filter_movies(year=filter_val, page=p, source=source)
            elif filter_type in ("danh-sach", "ds"):
                res = await crawler.filter_movies(category=filter_val, page=p, source=source)
            elif filter_type in ("the-loai", "tl"):
                res = await crawler.filter_movies(genre=filter_val, page=p, source=source)
            else:
                break

            items = res.get("items", [])
            for it in items:
                if ACTIVE_BATCH_PULL["cancel"]:
                    break

                slug = it.get("slug")
                if not slug:
                    continue

                total_movies += 1
                q_res = await queue_episodes_batch(
                    client=client,
                    message=message,
                    slug=slug,
                    source=source,
                    server_idx=0,
                    ep_numbers=None,
                    mode="seq",
                    force=False
                )
                if q_res.get("success"):
                    total_added_eps += q_res.get("added", 0)
                    total_skipped_eps += q_res.get("skipped", 0)

                if total_movies % 3 == 0:
                    try:
                        await status_msg.edit_text(
                            f"🔄 <b>Đang kéo phim về Cloud Tele (Trang {p}/{page_end})...</b>\n"
                            f"🎬 <b>Đã quét:</b> {total_movies} phim\n"
                            f"📥 <b>Đã thêm vào queue:</b> <code>{total_added_eps} tập mới</code>\n"
                            f"⏭ <b>Đã bỏ qua:</b> <code>{total_skipped_eps} tập trùng lặp</code>\n"
                            f"🛑 Gõ <code>/crawl_pull cancel</code> để dừng."
                        )
                    except Exception:
                        pass

                await asyncio.sleep(0.4)

        end_status = "🛑 <b>ĐÃ DỪNG TIẾN TRÌNH KÉO PHIM THEO YÊU CẦU!</b>" if ACTIVE_BATCH_PULL["cancel"] else "🎉 <b>HOÀN TẤT KÉO PHIM VỀ TELEGRAM CLOUD!</b>"
        await status_msg.edit_text(
            f"{end_status}\n"
            f"──────────────────────\n"
            f"🎬 <b>Tổng phim đã quét:</b> {total_movies} phim\n"
            f"📥 <b>Tập phim mới nạp vào queue:</b> <code>{total_added_eps} tập</code>\n"
            f"🛡 <b>Tập trùng lặp đã bỏ qua:</b> <code>{total_skipped_eps} tập</code>\n"
            f"🚀 <i>MovieBot sẽ tuần tự tải và lưu vào Topic Movie 317.</i>\n"
            f"📋 Dùng lệnh <code>/queue</code> để theo dõi."
        )
    except Exception as e:
        logger.error(f"Lỗi batch pull worker: {e}", exc_info=True)
        try:
            await status_msg.edit_text(f"⚠️ Có lỗi xảy ra trong quá trình kéo phim: {e}")
        except Exception:
            pass
    finally:
        ACTIVE_BATCH_PULL["running"] = False
        ACTIVE_BATCH_PULL["cancel"] = False


@bot.on_message((filters.command(["crawl_pull", "keophim", "batch_crawl"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_crawl_pull(client: Client, message: Message):
    """Lệnh kéo phim hàng loạt từ API về Telegram Cloud: /crawl_pull <loại> <giá_trị> [từ_trang] [đến_trang]"""
    args = message.text.split()[1:]
    if not args:
        await message.reply_text(
            "🌐 <b>KÉO PHIM HÀNG LOẠT VỀ CLOUD TELEGRAM (BATCH CRAWL PULL)</b>\n"
            "──────────────────────\n"
            "Tự động quét API và tải hàng loạt phim về Telegram Cloud với cơ chế chống tải trùng lặp tuyệt đối!\n\n"
            "👉 <b>Cú pháp:</b>\n"
            "• <code>/crawl_pull &lt;danh-sach|quoc-gia|nam|the-loai&gt; &lt;giá_trị&gt; [từ_trang] [đến_trang]</code>\n"
            "• <code>/crawl_pull cancel</code> (Dừng tiến trình kéo)\n\n"
            "👉 <b>Ví dụ:</b>\n"
            "• <code>/crawl_pull quoc-gia trung-quoc 1 2</code> (Kéo phim Trung Quốc trang 1 đến 2)\n"
            "• <code>/crawl_pull nam 2024 1 2</code> (Kéo phim phát hành năm 2024 trang 1-2)\n"
            "• <code>/crawl_pull danh-sach phim-bo 1 1</code> (Kéo phim bộ trang 1)\n"
            "• <code>/crawl_pull the-loai co-trang 1 2</code> (Kéo phim cổ trang trang 1-2)\n"
            "• <code>/crawl_pull phim lan-huong-nhu-co 1-40</code> (Kéo phim theo khoảng tập)\n\n"
            "💡 <i>Mỗi tập được định danh bằng item_id & hash, tự động bỏ qua tập đã có!</i>"
        )
        return

    cmd_type = args[0].lower().strip()
    if cmd_type == "cancel":
        if ACTIVE_BATCH_PULL["running"]:
            ACTIVE_BATCH_PULL["cancel"] = True
            await message.reply_text("🛑 <b>Đã gửi lệnh dừng tiến trình kéo phim hàng loạt!</b>")
        else:
            await message.reply_text("ℹ️ Hiện không có tiến trình kéo phim nào đang chạy.")
        return

    if cmd_type == "phim":
        if len(args) < 2:
            await message.reply_text("⚠️ Vui lòng nhập slug phim: <code>/crawl_pull phim &lt;slug&gt; [khoảng_tập]</code>")
            return
        slug = args[1].strip()
        rng = args[2].strip() if len(args) >= 3 else "all"
        message.text = f"/dl {slug} {rng}"
        await cmd_download_range(client, message)
        return

    if len(args) < 2:
        await message.reply_text("⚠️ Vui lòng nhập giá trị bộ lọc: ví dụ <code>/crawl_pull quoc-gia trung-quoc 1 2</code>")
        return

    filter_val = args[1].lower().strip()
    page_start = 1
    page_end = 1
    if len(args) >= 3 and args[2].isdigit():
        page_start = max(1, int(args[2]))
        page_end = page_start
    if len(args) >= 4 and args[3].isdigit():
        page_end = max(page_start, int(args[3]))

    # Giới hạn an toàn tối đa 10 trang mỗi lần quét
    if page_end - page_start > 10:
        page_end = page_start + 10

    if ACTIVE_BATCH_PULL["running"]:
        await message.reply_text(
            "⚠️ <b>Đang có một tiến trình kéo phim khác đang chạy!</b>\n"
            "👉 Hãy gõ <code>/crawl_pull cancel</code> để dừng tiến trình cũ trước khi tạo tiến trình mới."
        )
        return

    source = crawler.get_active_source()
    asyncio.create_task(
        _run_batch_pull_worker(
            client=client,
            message=message,
            filter_type=cmd_type,
            filter_val=filter_val,
            page_start=page_start,
            page_end=page_end,
            source=source
        )
    )


_RECENT_MWPLAYER_BRIDGES: Dict[str, float] = {}


@user.on_message(ALLOWED_GROUP_FILTER & filters.text)
async def bridge_mwplayer_bot_api_request(client: Client, message: Message):
    """
    Khi TMPlayer/MWPlayer g?i th?ng b?o qua Bot API (do TDLib tr?n ?i?n tho?i ch?a s?n s?ng),
    Telegram kh?ng chuy?n ti?p tin nh?n t? Bot sang Bot.
    Userbot (user_laptop) s? b?t b?n tin [MWPlayer] v? k?ch ho?t l?nh /dl t??ng ?ng.
    """
    txt = message.text or ""
    if "[MWPlayer] Y?u c?u k?o phim v? Tele Cloud" not in txt:
        return

    cmds = re.findall(r"(/dl@[A-Za-z0-9_]+\s+[^\r\n]+)", txt)
    if not cmds:
        return

    now = time.time()
    await asyncio.sleep(2.5)

    my_bot_uname = ""
    try:
        me_bot = await bot.get_me()
        my_bot_uname = (me_bot.username or "").lower()
    except Exception:
        my_bot_uname = "movie_bot_laptop_bot"

    for cmd_line in cmds:
        cmd_clean = cmd_line.strip()
        dedup_key = cmd_clean.lower()
        if now - _RECENT_MWPLAYER_BRIDGES.get(dedup_key, 0) < 30:
            continue
        _RECENT_MWPLAYER_BRIDGES[dedup_key] = now

        parts = cmd_clean.split()
        if len(parts) < 3:
            continue
        target_bot = parts[0].split("@")[-1].lower() if "@" in parts[0] else ""
        slug_val = parts[1].strip()

        from modules.core import active_jobs
        if any(slug_val in (getattr(j, "url", "") or "") or slug_val in (getattr(j, "file_prefix", "") or "") for j in active_jobs.values()):
            continue

        if target_bot == my_bot_uname:
            try:
                message.text = cmd_clean
                await cmd_download_range(bot, message)
            except Exception as e_local:
                logger.warning(f"[MWPlayer Bridge] L?i ch?y l?nh local {cmd_clean}: {e_local}")
        else:
            try:
                thread_id = getattr(message, "message_thread_id", None) or getattr(message, "topic_id", None)
                send_kwargs = {"chat_id": message.chat.id, "text": cmd_clean}
                if thread_id:
                    send_kwargs["message_thread_id"] = thread_id
                await user.send_message(**send_kwargs)
            except Exception as e_relay:
                logger.warning(f"[MWPlayer Bridge] L?i relay l?nh {cmd_clean}: {e_relay}")

