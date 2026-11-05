import html
import time
import asyncio
import logging
from typing import List, Dict, Any
from urllib.parse import quote, unquote

from pyrogram import Client, filters, errors
from pyrogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)

import db
from modules.core import bot, ALLOWED_GROUP_FILTER, get_max_concurrent_downloads
from modules.helpers import auto_delete_message, build_reply_keyboard, build_inline_menu_markup
from modules.jobs import enqueue_download_job
from modules.crawler import crawler, SOURCE_LABELS

logger = logging.getLogger("MovieBot.Crawler")

# Bộ nhớ đệm lưu danh sách phim trước đó để nút "Quay lại" phục hồi lại giao diện
CRAWLER_BACK_CACHE: Dict[Any, Dict[str, Any]] = {}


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


# ==========================================================
# 1. TÌM KIẾM PHIM ĐA NGUỒN TỰ ĐỘNG (/find, /phim, /timkiem)
# ==========================================================
@bot.on_message((filters.command(["find", "phim", "timkiem"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_find_movie(client: Client, message: Message):
    """Tìm kiếm phim đồng thời từ tất cả các nguồn (KKPhim, VSMov, NguonC)"""
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        reply = await message.reply_text(
            "⚠️ <b>Vui lòng nhập tên phim cần tìm!</b>\n\n"
            "👉 <i>Ví dụ:</i>\n"
            "• <code>/find Người Nhện</code>\n"
            "• <code>/find Ngọc Điệm Thu</code>\n"
            "• <code>/find One Piece</code>\n\n"
            "💡 <i>MovieBot sẽ tự động quét đồng thời cả 3 kho phim: KKPhim, VSMov và NguonC!</i>",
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
                f"❌ Không tìm thấy phim nào khớp với từ khóa: <b>{html.escape(keyword)}</b> trên cả 3 nguồn (KKPhim, VSMov, NguonC).\n"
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
@bot.on_callback_query(filters.regex(r"^kp_v:(.+):([a-z]+):(\d+)"))
async def cb_view_movie(client: Client, callback_query: CallbackQuery):
    """Hiển thị chi tiết phim và toàn bộ danh sách tập không cần phân trang"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))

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
                    srv_btns.append(InlineKeyboardButton(f"{badge} {s_clean[:14]}", callback_data=f"kp_v:{slug[:42]}:{source[:7]}:{s_i}"))
                btn_rows.append(srv_btns)

            text_lines.append(f"📡 <i>Server:</i> <b>{html.escape(server_name)}</b> ({total_eps} tập)")

            # Render TRỌN BỘ TẤT CẢ CÁC TẬP không cần phân trang (3 tập mỗi hàng)
            row = []
            for ep_idx, ep in enumerate(server_data):
                ep_name = ep.get("name", f"Tập {ep_idx + 1}")
                row.append(InlineKeyboardButton(f"📥 {ep_name[:12]}", callback_data=f"kp_d:{slug[:36]}:{source[:7]}:{server_idx}:{ep_idx}"))
                if len(row) == 3:
                    btn_rows.append(row)
                    row = []
            if row:
                btn_rows.append(row)

            # Nút tải toàn bộ: Tuần tự và Song song (nếu từ 2 tập trở lên)
            if total_eps > 1:
                btn_rows.append([
                    InlineKeyboardButton(f"🔄 Tải toàn bộ: Tuần tự ({total_eps} tập)", callback_data=f"kp_all:{slug[:34]}:{source[:7]}:{server_idx}:seq"),
                    InlineKeyboardButton(f"⚡ Song song ({total_eps} tập)", callback_data=f"kp_all:{slug[:34]}:{source[:7]}:{server_idx}:par")
                ])
            elif total_eps == 1:
                btn_rows.append([
                    InlineKeyboardButton("📥 Tải phim (Full)", callback_data=f"kp_d:{slug[:36]}:{source[:7]}:{server_idx}:0")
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
@bot.on_callback_query(filters.regex(r"^kp_d:(.+):([a-z]+):(\d+):(\d+)"))
async def cb_download_episode(client: Client, callback_query: CallbackQuery):
    """Tải 1 tập phim cụ thể và đưa vào hàng đợi MovieBot"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    ep_idx = int(callback_query.matches[0].group(4))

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
            await callback_query.message.reply_text(
                f"⚠️ <b>Tập phim này từ nguồn {src_tag} không hỗ trợ luồng tải trực tiếp!</b>\n\n"
                f"👉 <i>Gợi ý:</i> Bạn hãy dùng lệnh <code>/find</code> và bấm chọn bản phim có nhãn <b>[KKPhim]</b> hoặc <b>[VSMov]</b> để tải tốc độ cao mượt mà!",
                reply_markup=build_reply_keyboard()
            )
            return

        stream_url = stream_info["stream_url"]
        movie_name = movie.get("name") or slug
        ep_name = stream_info.get("ep_name", "Tập 01")
        quality = normalize_quality(movie.get("quality", "1080"))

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

        selected = {
            "url": stream_url,
            "referer": referer,
            "qualities": [quality],
            "file_size": 0,
        }
        task = {
            "title": clean_title,
            "page_url": f"https://{source}.crawler/{slug}",
            "thumbnail": poster_url,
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
        confirm_text = (
            f"✅ <b>Đã thêm vào hàng đợi tải kho phim!</b>\n"
            f"🎬 <b>Phim:</b> {html.escape(clean_title)}\n"
            f"📡 <b>Chất lượng:</b> {quality}p | <b>Nguồn:</b> {src_tag}\n"
            f"🚀 <i>MovieBot sẽ tự động tải luồng và đăng vào Topic Movie 317!</i>"
        )
        await callback_query.message.reply_text(confirm_text)

    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi khởi tạo tải phim: {e}")


# ==========================================================
# 5. TẢI TOÀN BỘ PHIM BỘ (TUẦN TỰ HOẶC SONG SONG)
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_all:(.+):([a-z]+):(\d+):([a-z]+)"))
async def cb_download_all_episodes(client: Client, callback_query: CallbackQuery):
    """Tải toàn bộ các tập của phim bộ với lựa chọn Tuần tự hoặc Song song"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    mode_chosen = callback_query.matches[0].group(4)  # "seq" hoặc "par"

    # Nếu chọn tuần tự -> chuyển concurrency limit về 1
    if mode_chosen == "seq":
        db.set_concurrency_limit(1)
        mode_label = "Tuần tự (1 tập/lần - An toàn, chống FloodWait)"
    else:
        db.set_concurrency_limit(2)
        mode_label = "Song song (2 tập cùng lúc - Tốc độ cao)"

    await callback_query.answer(f"Đang chuẩn bị tải {mode_label}...")

    try:
        detail = await crawler.get_movie_detail(slug, source=source)
        if not detail:
            return

        movie = detail.get("movie", {})
        episodes = detail.get("episodes", [])
        if not episodes or server_idx >= len(episodes):
            return

        server_obj = episodes[server_idx]
        server_data = server_obj.get("server_data", [])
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
        quality = normalize_quality(movie.get("quality", "1080"))
        poster_url = movie.get("thumb_url") or movie.get("poster_url")
        audio_tag = server_tag or movie.get("lang", "")

        added_count = 0
        skipped_count = 0

        for ep_idx in range(len(server_data)):
            stream_info = await crawler.extract_episode_stream(detail, server_idx=server_idx, ep_idx=ep_idx)
            if not stream_info or not stream_info.get("stream_url"):
                skipped_count += 1
                continue

            ep_name = stream_info.get("ep_name", f"Tập {ep_idx + 1}")
            clean_title = f"{movie_name} - {ep_name}"
            if audio_tag:
                clean_title = f"{clean_title} ({audio_tag})"
            stream_url = stream_info["stream_url"]
            referer = stream_info.get("referer", "https://phimapi.com/")

            selected = {
                "url": stream_url,
                "referer": referer,
                "qualities": [quality],
                "file_size": 0,
            }
            task = {
                "title": clean_title,
                "page_url": f"https://{source}.crawler/{slug}",
                "thumbnail": poster_url,
            }

            # silent=True để tránh gửi hàng chục tin nhắn gây Telegram FloodWait
            await enqueue_download_job(
                client=client,
                message=callback_query.message,
                task=task,
                selected=selected,
                idx=0,
                quality=quality,
                reuse_message=False,
                silent=True
            )
            added_count += 1
            await asyncio.sleep(0.04)

        if added_count == 0:
            src_tag = SOURCE_LABELS.get(source, source.upper())
            await callback_query.message.reply_text(
                f"❌ <b>Không thể tải các tập của phim này từ nguồn {src_tag}!</b>\n\n"
                f"💡 Nguồn này sử dụng server bảo vệ chống tải tự động. Vui lòng bấm chọn bản phim có nhãn <b>[KKPhim]</b> hoặc <b>[VSMov]</b> để tải đầy đủ các tập!"
            )
            return

        await callback_query.message.reply_text(
            f"✅ <b>Đã thêm thành công {added_count} tập phim '{html.escape(movie_name)}' ({quality}p) vào hàng đợi!</b>\n"
            f"⚙️ <b>Chế độ tải:</b> {mode_label}\n"
            f"🚀 Các tập sẽ tự động tải và upload vào Topic Movie 317.\n"
            f"📋 Dùng lệnh <code>/queue</code> để xem tiến trình tải."
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi: {e}")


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
@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^🔍 Tìm phim$"))
async def reply_btn_find_movie(client: Client, message: Message):
    """Bấm nút '🔍 Tìm phim' trên bàn phím Reply Keyboard"""
    await message.reply_text(
        "🔍 <b>TÌM KIẾM PHIM ĐA NGUỒN (KKPhim, VSMov, NguonC):</b>\n\n"
        "👉 Gõ lệnh theo cú pháp: <code>/find &lt;tên phim&gt;</code>\n\n"
        "<i>Ví dụ:</i>\n"
        "• <code>/find Người Nhện</code>\n"
        "• <code>/find Ngọc Điệm Thu</code>\n"
        "• <code>/find One Piece</code>\n\n"
        "💡 Hệ thống sẽ tự động quét cả 3 kho phim và trả về đầy đủ các bản phim để bạn chọn!",
        reply_markup=build_reply_keyboard()
    )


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
    sources = ["phimapi", "vsmov", "nguonc"]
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
    """Gợi ý tìm phim khi bấm từ /menu"""
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🔍 <b>TÌM KIẾM PHIM:</b>\n\n"
        "👉 Gõ lệnh: <code>/find &lt;tên phim&gt;</code>\n"
        "<i>Ví dụ:</i> <code>/find Người Nhện</code>"
    )


@bot.on_callback_query(filters.regex(r"^menu_latest_movies$"))
async def cb_menu_latest_movies(client: Client, callback_query: CallbackQuery):
    """Mở phim mới khi bấm từ /menu"""
    await callback_query.answer()
    await cmd_latest_movies(client, callback_query.message)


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
