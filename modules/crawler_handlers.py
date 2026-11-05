import html
import asyncio
from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from modules.core import bot, ALLOWED_GROUP_FILTER
from modules.helpers import auto_delete_message
from modules.jobs import enqueue_download_job
from modules.crawler import crawler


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


@bot.on_message((filters.command(["find", "phim", "timkiem"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_find_movie(client: Client, message: Message):
    """Tìm kiếm phim từ kho phim mở KKPhim (phimapi.com)"""
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        reply = await message.reply_text(
            "⚠️ <b>Vui lòng nhập tên phim cần tìm!</b>\n\n"
            "👉 <i>Ví dụ:</i>\n"
            "• <code>/find Người Nhện</code>\n"
            "• <code>/find One Piece</code>\n"
            "• <code>/find Avatar</code>"
        )
        asyncio.create_task(auto_delete_message(reply, 15))
        return

    keyword = args[1].strip()
    status_msg = await message.reply_text(f"🔍 Đang tìm kiếm phim: <b>{html.escape(keyword)}</b>...")

    try:
        items = await crawler.search_movie(keyword)
        if not items:
            await status_msg.edit_text(f"❌ Không tìm thấy phim nào khớp với từ khóa: <b>{html.escape(keyword)}</b>")
            asyncio.create_task(auto_delete_message(status_msg, 20))
            return

        buttons = []
        for item in items[:8]:  # Lấy 8 kết quả phù hợp nhất
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            label = f"🎬 {name} ({year})" if year else f"🎬 {name}"
            buttons.append([InlineKeyboardButton(label[:40], callback_data=f"kp_v:{slug[:45]}")])

        buttons.append([InlineKeyboardButton("❌ Đóng tìm kiếm", callback_data="kp_close")])
        markup = InlineKeyboardMarkup(buttons)

        await status_msg.edit_text(
            f"🎬 <b>Tìm thấy {len(items)} phim cho từ khóa:</b> <code>{html.escape(keyword)}</code>\n"
            f"👇 <i>Bấm vào tên phim để chọn tập và tải vào kho Telegram:</i>",
            reply_markup=markup
        )
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Có lỗi xảy ra khi tìm phim: {e}")
        asyncio.create_task(auto_delete_message(status_msg, 15))


@bot.on_message((filters.command(["phimmoi", "hot"]) & (ALLOWED_GROUP_FILTER | filters.private)))
async def cmd_latest_movies(client: Client, message: Message):
    """Lấy danh sách các phim mới cập nhật hôm nay từ kho phim"""
    status_msg = await message.reply_text("🔥 Đang lấy danh sách phim mới cập nhật...")
    try:
        items = await crawler.get_latest_movies(page=1)
        if not items:
            await status_msg.edit_text("❌ Không lấy được danh sách phim mới lúc này.")
            return

        buttons = []
        for item in items[:10]:
            name = item.get("name") or "Phim"
            year = item.get("year", "")
            slug = item.get("slug", "")
            label = f"🔥 {name} ({year})" if year else f"🔥 {name}"
            buttons.append([InlineKeyboardButton(label[:40], callback_data=f"kp_v:{slug[:45]}")])

        buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="kp_close")])
        markup = InlineKeyboardMarkup(buttons)

        await status_msg.edit_text(
            "🔥 <b>Top phim mới cập nhật hôm nay (KKPhim):</b>\n"
            "👇 <i>Chọn phim để xem danh sách tập và tải về kho Telegram:</i>",
            reply_markup=markup
        )
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Lỗi: {e}")


@bot.on_callback_query(filters.regex(r"^kp_v:(.+)"))
async def cb_view_movie(client: Client, callback_query: CallbackQuery):
    """Hiển thị chi tiết phim và danh sách tập phim"""
    slug = callback_query.matches[0].group(1)
    await callback_query.answer("Đang nạp danh sách tập...")

    try:
        detail = await crawler.get_movie_detail(slug)
        if not detail:
            await callback_query.message.reply_text("❌ Không thể lấy thông tin phim này.")
            return

        movie = detail.get("movie", {})
        episodes = detail.get("episodes", [])

        name = movie.get("name") or slug
        orig_name = movie.get("origin_name", "")
        year = movie.get("year", "")
        quality = movie.get("quality", "HD")
        lang = movie.get("lang", "Vietsub")
        content = movie.get("content", "").replace("<p>", "").replace("</p>", "").strip()
        if len(content) > 180:
            content = content[:180] + "..."

        text_lines = [
            f"🎬 <b>{html.escape(name)}</b>",
        ]
        if orig_name:
            text_lines.append(f"📌 <i>Tên gốc:</i> {html.escape(orig_name)}")
        text_lines.append(f"📅 <b>Năm:</b> {year} | <b>Chất lượng:</b> {quality} | <b>Bản:</b> {lang}")
        if content:
            text_lines.append(f"\n📖 <i>{html.escape(content)}</i>")

        text_lines.append("\n👇 <b>Chọn tập cần tải lên kho phim Telegram:</b>")

        btn_rows = []
        if episodes:
            # Mặc định lấy server đầu tiên (thường là Vietsub)
            server = episodes[0]
            server_name = server.get("server_name", "Vietsub")
            server_data = server.get("server_data", [])

            text_lines.append(f"📡 <i>Server:</i> <b>{html.escape(server_name)}</b> ({len(server_data)} tập)")

            # Tạo lưới 3 tập mỗi hàng
            row = []
            for ep_idx, ep in enumerate(server_data):
                ep_name = ep.get("name", f"Tập {ep_idx + 1}")
                row.append(InlineKeyboardButton(f"📥 {ep_name}", callback_data=f"kp_d:{slug[:35]}:0:{ep_idx}"))
                if len(row) == 3:
                    btn_rows.append(row)
                    row = []
            if row:
                btn_rows.append(row)

            # Nút tải toàn bộ nếu có nhiều tập
            if len(server_data) > 1:
                btn_rows.append([InlineKeyboardButton(f"⚡ Tải toàn bộ {len(server_data)} tập", callback_data=f"kp_all:{slug[:35]}:0")])

        btn_rows.append([InlineKeyboardButton("🔙 Quay lại", callback_data="kp_close")])

        await callback_query.message.edit_text(
            "\n".join(text_lines),
            reply_markup=InlineKeyboardMarkup(btn_rows)
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi: {e}")


@bot.on_callback_query(filters.regex(r"^kp_d:(.+):(\d+):(\d+)"))
async def cb_download_episode(client: Client, callback_query: CallbackQuery):
    """Tải 1 tập phim cụ thể và đưa vào hàng đợi MovieBot để re-up Telegram"""
    slug = callback_query.matches[0].group(1)
    server_idx = int(callback_query.matches[0].group(2))
    ep_idx = int(callback_query.matches[0].group(3))

    await callback_query.answer("Đang lấy link luồng m3u8...")

    try:
        detail = await crawler.get_movie_detail(slug)
        if not detail:
            await callback_query.message.reply_text("❌ Không lấy được thông tin tập phim.")
            return

        movie = detail.get("movie", {})
        ep_info = crawler.extract_episode_m3u8(detail, server_idx=server_idx, ep_idx=ep_idx)
        if not ep_info or not ep_info.get("link_m3u8"):
            await callback_query.message.reply_text("❌ Không tìm thấy link luồng m3u8 cho tập này.")
            return

        movie_name = movie.get("name") or slug
        ep_name = ep_info.get("ep_name", "Tập 01")
        lang = movie.get("lang", "Vietsub")
        quality = normalize_quality(movie.get("quality", "1080"))

        clean_title = f"{movie_name} - {ep_name}"
        if lang:
            clean_title = f"{clean_title} ({lang})"

        link_m3u8 = ep_info["link_m3u8"]
        poster_url = movie.get("thumb_url") or movie.get("poster_url")

        selected = {
            "url": link_m3u8,
            "referer": "https://phimapi.com/",
            "qualities": [quality],
            "file_size": 0,
        }
        task = {
            "title": clean_title,
            "page_url": f"https://phimapi.com/phim/{slug}",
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
            f"📡 <b>Chất lượng:</b> {quality}p | {lang}\n"
            f"🚀 <i>MovieBot sẽ tự động tải luồng m3u8 và đăng vào Topic Movie 317!</i>"
        )
        await callback_query.message.reply_text(confirm_text)

    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi khởi tạo tải phim: {e}")


@bot.on_callback_query(filters.regex(r"^kp_all:(.+):(\d+)"))
async def cb_download_all_episodes(client: Client, callback_query: CallbackQuery):
    """Tải toàn bộ các tập của phim bộ vào hàng đợi MovieBot"""
    slug = callback_query.matches[0].group(1)
    server_idx = int(callback_query.matches[0].group(2))

    await callback_query.answer("Đang thêm toàn bộ các tập vào hàng đợi...")

    try:
        detail = await crawler.get_movie_detail(slug)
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
        for ep_idx, ep in enumerate(server_data):
            link_m3u8 = ep.get("link_m3u8")
            if not link_m3u8:
                continue

            ep_name = ep.get("name", f"Tập {ep_idx + 1}")
            clean_title = f"{movie_name} - {ep_name}"

            selected = {
                "url": link_m3u8,
                "referer": "https://phimapi.com/",
                "qualities": [quality],
                "file_size": 0,
            }
            task = {
                "title": clean_title,
                "page_url": f"https://phimapi.com/phim/{slug}",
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
            await asyncio.sleep(0.05)

        await callback_query.message.reply_text(
            f"✅ <b>Đã thêm thành công {added_count} tập phim '{html.escape(movie_name)}' ({quality}p) vào hàng đợi!</b>\n"
            f"⚡ Các tập sẽ được tải song song và lần lượt upload vào Topic Movie 317.\n"
            f"📋 Dùng lệnh <code>/queue</code> để xem tiến trình tải."
        )
    except Exception as e:
        await callback_query.message.reply_text(f"⚠️ Lỗi: {e}")


@bot.on_callback_query(filters.regex(r"^kp_close$"))
async def cb_close_crawler(client: Client, callback_query: CallbackQuery):
    """Đóng bảng tìm kiếm phim"""
    await callback_query.answer()
    try:
        await callback_query.message.delete()
    except Exception:
        pass
