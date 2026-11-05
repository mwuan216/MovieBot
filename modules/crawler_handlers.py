import html
import asyncio
from typing import List, Dict, Any
from urllib.parse import quote, unquote

from pyrogram import Client, filters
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

PAGE_EPISODES_SIZE = 15  # 15 tập mỗi trang (3 tập x 5 hàng)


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


def build_source_selector_row(active_src: str, action: str, param: str = "") -> List[InlineKeyboardButton]:
    """Tạo hàng nút chọn nguồn phim: PhimAPI, VSMov, NguonC"""
    buttons = []
    sources = [
        ("phimapi", "PhimAPI"),
        ("vsmov", "VSMov"),
        ("nguonc", "NguonC")
    ]
    for key, name in sources:
        bullet = "🔘" if key == active_src else "⚪"
        safe_param = quote(param)[:30] if param else "_"
        cb_data = f"kp_src:{key}:{action}:{safe_param}"
        buttons.append(InlineKeyboardButton(f"{bullet} {name}", callback_data=cb_data))
    return buttons


# ==========================================================
# 1. TÌM KIẾM PHIM (/find, /phim, /timkiem)
# ==========================================================
@bot.on_message((filters.command(["find", "phim", "timkiem"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_find_movie(client: Client, message: Message):
    """Tìm kiếm phim từ các kho phim đa nguồn"""
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        reply = await message.reply_text(
            "⚠️ <b>Vui lòng nhập tên phim cần tìm!</b>\n\n"
            "👉 <i>Ví dụ:</i>\n"
            "• <code>/find Người Nhện</code>\n"
            "• <code>/find One Piece</code>\n"
            "• <code>/find Avatar</code>\n\n"
            "💡 <i>Bạn cũng có thể bấm nút <b>'🔍 Tìm phim'</b> hoặc <b>'🔥 Phim mới'</b> ở bàn phím bên dưới.</i>",
            reply_markup=build_reply_keyboard()
        )
        asyncio.create_task(auto_delete_message(reply, 20))
        return

    keyword = args[1].strip()
    active_src = crawler.get_active_source()
    src_title = SOURCE_LABELS.get(active_src, active_src.upper())
    status_msg = await message.reply_text(f"🔍 Đang tìm kiếm <b>{html.escape(keyword)}</b> từ <b>{src_title}</b>...")

    try:
        items = await crawler.search_movie(keyword, source=active_src)
        if not items:
            markup = InlineKeyboardMarkup([
                build_source_selector_row(active_src, "s", keyword),
                [InlineKeyboardButton("❌ Đóng tìm kiếm", callback_data="kp_close")]
            ])
            await status_msg.edit_text(
                f"❌ Không tìm thấy phim nào khớp với từ khóa: <b>{html.escape(keyword)}</b> trên nguồn <b>{src_title}</b>.\n"
                f"👇 <i>Hãy thử bấm chọn nguồn khác ở trên:</i>",
                reply_markup=markup
            )
            return

        buttons = [build_source_selector_row(active_src, "s", keyword)]
        for item in items[:8]:  # 8 kết quả phù hợp nhất
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            label = f"🎬 {name} ({year})" if year else f"🎬 {name}"
            buttons.append([InlineKeyboardButton(label[:42], callback_data=f"kp_v:{slug[:40]}:{active_src[:7]}:0:1")])

        buttons.append([InlineKeyboardButton("❌ Đóng tìm kiếm", callback_data="kp_close")])
        markup = InlineKeyboardMarkup(buttons)

        await status_msg.edit_text(
            f"🎬 <b>Tìm thấy {len(items)} phim cho từ khóa:</b> <code>{html.escape(keyword)}</code>\n"
            f"📡 <b>Nguồn:</b> {src_title}\n"
            f"👇 <i>Bấm vào tên phim để xem tập & tải, hoặc bấm nút đổi nguồn khác:</i>",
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
            markup = InlineKeyboardMarkup([
                build_source_selector_row(active_src, "l", "1"),
                [InlineKeyboardButton("❌ Đóng", callback_data="kp_close")]
            ])
            await status_msg.edit_text(
                f"❌ Chưa nạp được danh sách phim mới từ nguồn <b>{src_title}</b>.\n"
                f"👇 <i>Thử đổi nguồn khác:</i>",
                reply_markup=markup
            )
            return

        buttons = [build_source_selector_row(active_src, "l", "1")]
        for item in items[:10]:
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            label = f"🔥 {name} ({year})" if year else f"🔥 {name}"
            buttons.append([InlineKeyboardButton(label[:42], callback_data=f"kp_v:{slug[:40]}:{active_src[:7]}:0:1")])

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


# ==========================================================
# 3. XỬ LÝ CHUYỂN ĐỔI NGUỒN PHIM (CALLBACK SOURCE SELECTOR)
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_src:([a-z]+):([a-z]):(.*)"))
async def cb_switch_source(client: Client, callback_query: CallbackQuery):
    """Người dùng bấm đổi nguồn phim trên giao diện tìm kiếm hoặc phim mới"""
    new_src = callback_query.matches[0].group(1)
    action = callback_query.matches[0].group(2)
    param = unquote(callback_query.matches[0].group(3))
    if param == "_":
        param = ""

    db.set_crawler_source(new_src)
    src_title = SOURCE_LABELS.get(new_src, new_src.upper())
    await callback_query.answer(f"🌐 Đã chuyển sang nguồn: {src_title}")

    try:
        if action == "s" and param:
            # Tìm kiếm với từ khóa param
            items = await crawler.search_movie(param, source=new_src)
            buttons = [build_source_selector_row(new_src, "s", param)]
            if items:
                for item in items[:8]:
                    name = item.get("name") or "Phim"
                    year = item.get("year", "")
                    slug = item.get("slug", "")
                    label = f"🎬 {name} ({year})" if year else f"🎬 {name}"
                    buttons.append([InlineKeyboardButton(label[:42], callback_data=f"kp_v:{slug[:40]}:{new_src[:7]}:0:1")])
            buttons.append([InlineKeyboardButton("❌ Đóng tìm kiếm", callback_data="kp_close")])

            status_text = (
                f"🎬 <b>Kết quả tìm kiếm cho từ khóa:</b> <code>{html.escape(param)}</code>\n"
                f"📡 <b>Nguồn:</b> {src_title} ({len(items)} kết quả)\n"
                f"👇 <i>Chọn phim hoặc bấm nút đổi nguồn khác:</i>"
            ) if items else (
                f"❌ Không tìm thấy phim nào cho từ khóa: <code>{html.escape(param)}</code> trên <b>{src_title}</b>.\n"
                f"👇 <i>Thử bấm chọn nguồn khác ở trên:</i>"
            )
            await callback_query.message.edit_text(status_text, reply_markup=InlineKeyboardMarkup(buttons))

        else:
            # Danh sách phim mới
            page = int(param) if param.isdigit() else 1
            items = await crawler.get_latest_movies(page=page, source=new_src)
            buttons = [build_source_selector_row(new_src, "l", str(page))]
            if items:
                for item in items[:10]:
                    name = item.get("name") or "Phim"
                    year = item.get("year", "")
                    slug = item.get("slug", "")
                    label = f"🔥 {name} ({year})" if year else f"🔥 {name}"
                    buttons.append([InlineKeyboardButton(label[:42], callback_data=f"kp_v:{slug[:40]}:{new_src[:7]}:0:1")])
            buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])

            status_text = (
                f"🔥 <b>Top phim mới cập nhật hôm nay:</b>\n"
                f"📡 <b>Nguồn:</b> {src_title}\n"
                f"👇 <i>Chọn phim để xem danh sách tập và tải về kho Telegram:</i>"
            )
            await callback_query.message.edit_text(status_text, reply_markup=InlineKeyboardMarkup(buttons))

    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi chuyển nguồn: {e}")


# ==========================================================
# 4. XEM CHI TIẾT PHIM & CHỌN TẬP PHIM (PAGINATION)
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_v:(.+):([a-z]+):(\d+):(\d+)"))
async def cb_view_movie_paginated(client: Client, callback_query: CallbackQuery):
    """Hiển thị chi tiết phim, danh sách tập phân trang và các tùy chọn tải"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    current_page = int(callback_query.matches[0].group(4))

    await callback_query.answer("Đang nạp thông tin phim...")

    try:
        detail = await crawler.get_movie_detail(slug, source=source)
        if not detail:
            await callback_query.message.reply_text("❌ Không thể lấy thông tin phim này từ nguồn đã chọn.")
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

        text_lines = [
            f"🎬 <b>{html.escape(name)}</b>",
        ]
        if orig_name:
            text_lines.append(f"📌 <i>Tên gốc:</i> {html.escape(orig_name)}")
        src_label = SOURCE_LABELS.get(source, source.upper())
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
            server_name = server.get("server_name", "Vietsub")
            server_data = server.get("server_data", [])
            total_eps = len(server_data)

            # Nếu có nhiều server, thêm hàng nút chuyển server
            if len(episodes) > 1:
                srv_btns = []
                for s_i, s_item in enumerate(episodes[:3]):
                    s_title = s_item.get("server_name", f"Server #{s_i+1}")[:12]
                    badge = "🔘" if s_i == server_idx else "⚪"
                    srv_btns.append(InlineKeyboardButton(f"{badge} {s_title}", callback_data=f"kp_v:{slug[:35]}:{source[:7]}:{s_i}:1"))
                btn_rows.append(srv_btns)

            text_lines.append(f"📡 <i>Server:</i> <b>{html.escape(server_name)}</b> ({total_eps} tập)")

            # Phân trang tập: 15 tập/trang
            total_pages = max(1, (total_eps + PAGE_EPISODES_SIZE - 1) // PAGE_EPISODES_SIZE)
            current_page = max(1, min(current_page, total_pages))

            start_idx = (current_page - 1) * PAGE_EPISODES_SIZE
            end_idx = min(start_idx + PAGE_EPISODES_SIZE, total_eps)
            page_data = server_data[start_idx:end_idx]

            # Tạo lưới 3 tập mỗi hàng
            row = []
            for i, ep in enumerate(page_data):
                real_ep_idx = start_idx + i
                ep_name = ep.get("name", f"Tập {real_ep_idx + 1}")
                row.append(InlineKeyboardButton(f"📥 {ep_name[:12]}", callback_data=f"kp_d:{slug[:32]}:{source[:7]}:{server_idx}:{real_ep_idx}"))
                if len(row) == 3:
                    btn_rows.append(row)
                    row = []
            if row:
                btn_rows.append(row)

            # Thanh điều hướng phân trang nếu > 1 trang
            if total_pages > 1:
                nav_row = []
                if current_page > 1:
                    nav_row.append(InlineKeyboardButton("◀️ Trước", callback_data=f"kp_v:{slug[:35]}:{source[:7]}:{server_idx}:{current_page - 1}"))
                nav_row.append(InlineKeyboardButton(f"📄 Trang {current_page}/{total_pages}", callback_data="kp_noop"))
                if current_page < total_pages:
                    nav_row.append(InlineKeyboardButton("Sau ▶️", callback_data=f"kp_v:{slug[:35]}:{source[:7]}:{server_idx}:{current_page + 1}"))
                btn_rows.append(nav_row)

            # Nút tải toàn bộ nếu có từ 2 tập trở lên: Có 2 lựa chọn Tuần tự và Song song
            if total_eps > 1:
                btn_rows.append([
                    InlineKeyboardButton(f"🔄 Tải toàn bộ: Tuần tự ({total_eps} tập)", callback_data=f"kp_all:{slug[:30]}:{source[:7]}:{server_idx}:seq"),
                    InlineKeyboardButton(f"⚡ Song song ({total_eps} tập)", callback_data=f"kp_all:{slug[:30]}:{source[:7]}:{server_idx}:par")
                ])

        btn_rows.append([InlineKeyboardButton("🔙 Quay lại", callback_data="kp_close")])

        await callback_query.message.edit_text(
            "\n".join(text_lines),
            reply_markup=InlineKeyboardMarkup(btn_rows)
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi hiển thị phim: {e}")


@bot.on_callback_query(filters.regex(r"^kp_noop$"))
async def cb_noop(client: Client, callback_query: CallbackQuery):
    """Nút thông tin trang không làm gì khi bấm"""
    await callback_query.answer()


# ==========================================================
# 5. TẢI 1 TẬP PHIM CỤ THỂ
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_d:(.+):([a-z]+):(\d+):(\d+)"))
async def cb_download_episode(client: Client, callback_query: CallbackQuery):
    """Tải 1 tập phim cụ thể và đưa vào hàng đợi MovieBot"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    ep_idx = int(callback_query.matches[0].group(4))

    await callback_query.answer("Đang lấy luồng stream...")

    try:
        detail = await crawler.get_movie_detail(slug, source=source)
        if not detail:
            await callback_query.message.reply_text("❌ Không lấy được thông tin tập phim.")
            return

        movie = detail.get("movie", {})
        stream_info = await crawler.extract_episode_stream(detail, server_idx=server_idx, ep_idx=ep_idx)
        if not stream_info or not stream_info.get("stream_url"):
            await callback_query.message.reply_text("❌ Không tìm thấy link luồng phát cho tập này.")
            return

        movie_name = movie.get("name") or slug
        ep_name = stream_info.get("ep_name", "Tập 01")
        lang = movie.get("lang", "Vietsub")
        quality = normalize_quality(movie.get("quality", "1080"))

        clean_title = f"{movie_name} - {ep_name}"
        if lang:
            clean_title = f"{clean_title} ({lang})"

        stream_url = stream_info["stream_url"]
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

        confirm_text = (
            f"✅ <b>Đã thêm vào hàng đợi tải kho phim!</b>\n"
            f"🎬 <b>Phim:</b> {html.escape(clean_title)}\n"
            f"📡 <b>Chất lượng:</b> {quality}p | <b>Nguồn:</b> {source.upper()}\n"
            f"🚀 <i>MovieBot sẽ tự động tải luồng và đăng vào Topic Movie 317!</i>"
        )
        await callback_query.message.reply_text(confirm_text)

    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi khởi tạo tải phim: {e}")


# ==========================================================
# 6. TẢI TOÀN BỘ PHIM BỘ (TUẦN TỰ HOẶC SONG SONG)
# ==========================================================
@bot.on_callback_query(filters.regex(r"^kp_all:(.+):([a-z]+):(\d+):([a-z]+)"))
async def cb_download_all_episodes(client: Client, callback_query: CallbackQuery):
    """Tải toàn bộ các tập của phim bộ với lựa chọn Tuần tự hoặc Song song"""
    slug = callback_query.matches[0].group(1)
    source = callback_query.matches[0].group(2)
    server_idx = int(callback_query.matches[0].group(3))
    mode_chosen = callback_query.matches[0].group(4)  # "seq" hoặc "par"

    # Nếu người dùng bấm tải tuần tự, đảm bảo concurrency limit chuyển thành 1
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

        server_data = episodes[server_idx].get("server_data", [])
        movie_name = movie.get("name") or slug
        quality = normalize_quality(movie.get("quality", "1080"))
        poster_url = movie.get("thumb_url") or movie.get("poster_url")

        added_count = 0
        for ep_idx in range(len(server_data)):
            stream_info = await crawler.extract_episode_stream(detail, server_idx=server_idx, ep_idx=ep_idx)
            if not stream_info or not stream_info.get("stream_url"):
                continue

            ep_name = stream_info.get("ep_name", f"Tập {ep_idx + 1}")
            clean_title = f"{movie_name} - {ep_name}"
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

        await callback_query.message.reply_text(
            f"✅ <b>Đã thêm thành công {added_count} tập phim '{html.escape(movie_name)}' ({quality}p) vào hàng đợi!</b>\n"
            f"⚙️ <b>Chế độ tải:</b> {mode_label}\n"
            f"🚀 Các tập sẽ tự động tải và upload vào Topic Movie 317.\n"
            f"📋 Dùng lệnh <code>/queue</code> để xem tiến trình tải."
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi: {e}")


# ==========================================================
# 7. ĐỔI CHẾ ĐỘ TẢI TUẦN TỰ / SONG SONG (/concurrency, /parallel)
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
# 8. ĐỔI KHO PHIM (/source_movie, /nguonphim)
# ==========================================================
@bot.on_message((filters.command(["source_movie", "nguonphim"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_source_movie(client: Client, message: Message):
    """Lệnh cài đặt nguồn phim mặc định"""
    curr = crawler.get_active_source()
    src_title = SOURCE_LABELS.get(curr, curr.upper())

    buttons = []
    for k, v in SOURCE_LABELS.items():
        bullet = "🔘" if k == curr else "⚪"
        buttons.append([InlineKeyboardButton(f"{bullet} {v}", callback_data=f"set_src:{k}")])
    buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])

    await message.reply_text(
        f"🌐 <b>CÀI ĐẶT NGUỒN PHIM MẶC ĐỊNH:</b>\n\n"
        f"📌 <b>Nguồn hiện tại:</b> <code>{src_title}</code>\n\n"
        f"👇 <i>Chọn kho phim bạn muốn ưu tiên tìm kiếm và tải:</i>",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


@bot.on_callback_query(filters.regex(r"^set_src:([a-z]+)"))
async def cb_set_source_movie(client: Client, callback_query: CallbackQuery):
    """Callback chọn nguồn phim"""
    src = callback_query.matches[0].group(1)
    db.set_crawler_source(src)
    src_title = SOURCE_LABELS.get(src, src.upper())
    await callback_query.answer(f"✅ Đã chọn nguồn: {src_title}", show_alert=True)

    buttons = []
    for k, v in SOURCE_LABELS.items():
        bullet = "🔘" if k == src else "⚪"
        buttons.append([InlineKeyboardButton(f"{bullet} {v}", callback_data=f"set_src:{k}")])
    buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])

    try:
        await callback_query.message.edit_text(
            f"🌐 <b>CÀI ĐẶT NGUỒN PHIM MẶC ĐỊNH:</b>\n\n"
            f"📌 <b>Nguồn hiện tại:</b> <code>{src_title}</code>\n\n"
            f"✅ <i>Cài đặt đã được lưu! Tất cả các lệnh tìm kiếm và phim mới sẽ dùng nguồn này.</i>",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
    except Exception:
        pass


# ==========================================================
# 9. XỬ LÝ CÁC NÚT BẤM TRÊN REPLY KEYBOARD & INLINE MENU
# ==========================================================
@bot.on_message(ALLOWED_GROUP_FILTER & filters.regex(r"^🔍 Tìm phim$"))
async def reply_btn_find_movie(client: Client, message: Message):
    """Bấm nút '🔍 Tìm phim' trên bàn phím Reply Keyboard"""
    curr = crawler.get_active_source()
    src_title = SOURCE_LABELS.get(curr, curr.upper())
    await message.reply_text(
        f"🔍 <b>TÌM KIẾM PHIM ({src_title}):</b>\n\n"
        f"👉 Gõ lệnh theo cú pháp: <code>/find &lt;tên phim&gt;</code>\n\n"
        f"<i>Ví dụ:</i>\n"
        f"• <code>/find Người Nhện</code>\n"
        f"• <code>/find One Piece</code>\n"
        f"• <code>/find Avatar</code>\n\n"
        f"💡 Hoặc bấm <b>'🔥 Phim mới'</b> để xem danh sách cập nhật hôm nay."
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
        "<i>Ví dụ:</i> <code>/find One Piece</code>"
    )


@bot.on_callback_query(filters.regex(r"^menu_latest_movies$"))
async def cb_menu_latest_movies(client: Client, callback_query: CallbackQuery):
    """Mở phim mới khi bấm từ /menu"""
    await callback_query.answer()
    await cmd_latest_movies(client, callback_query.message)


@bot.on_callback_query(filters.regex(r"^kp_close$"))
async def cb_close_crawler(client: Client, callback_query: CallbackQuery):
    """Đóng bảng tìm kiếm phim"""
    await callback_query.answer()
    try:
        await callback_query.message.delete()
    except Exception:
        pass
