import sys
import os
import re

# Ép console Windows sử dụng UTF-8
if sys.platform.startswith("win"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

import asyncio
import time

try:
    loop = asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

from pyrogram import Client, filters
from pyrogram.types import Message
import config
import db
from downloader import (
    extract_available_resolutions,
    download_with_format_id,
    make_progress_bar
)

db.init_db()

app = Client(
    "my_movie_vault",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    workers=6
)

# Khóa bot: Chỉ nhận tin nhắn của bạn và chỉ trong Group điều khiển chỉ định
ALLOWED_CHAT_FILTER = filters.me & filters.chat(config.CONTROL_GROUP_ID)
PENDING_TASKS = {}


class UploadTracker:
    def __init__(self, message: Message):
        self.message = message
        self.last_update = 0.0

    async def callback(self, current, total):
        now = time.time()
        if now - self.last_update < 3.5 and current != total:
            return
        self.last_update = now

        percent = (current / total * 100) if total > 0 else 0.0
        bar = make_progress_bar(percent)
        cur_mb = current / (1024 * 1024)
        tot_mb = total / (1024 * 1024)

        try:
            await self.message.edit_text(
                f"📤 **Đang đẩy vào Saved Messages...**\n"
                f"{bar}\n"
                f"📊 Đã gửi: `{cur_mb:.1f} MB` / `{tot_mb:.1f} MB`"
            )
        except Exception:
            pass


async def execute_download_and_upload(client: Client, status_msg: Message, stream_url: str, referer: str, format_id: str, label: str):
    """Hàm lõi phụ trách tải, theo dõi tiến trình và upload lên Saved Messages"""
    current_loop = asyncio.get_running_loop()
    file_paths = []

    def sync_progress_callback(text_to_show):
        async def edit_coro():
            try:
                await status_msg.edit_text(text_to_show)
            except Exception:
                pass
        asyncio.run_coroutine_threadsafe(edit_coro(), current_loop)

    try:
        file_paths, title = await current_loop.run_in_executor(
            None,
            download_with_format_id,
            stream_url,
            referer,
            format_id,
            f"vid_{status_msg.id}",
            config.DOWNLOAD_DIR,
            sync_progress_callback
        )

        total_parts = len(file_paths)
        for idx, file_path in enumerate(file_paths, start=1):
            part_suffix = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""
            part_size_mb = os.path.getsize(file_path) / (1024 * 1024)

            tracker = UploadTracker(status_msg)
            await client.send_video(
                chat_id="me",
                video=file_path,
                caption=f"🎬 **{title}{part_suffix}** [{label}]\n💾 `{part_size_mb:.1f} MB`\n🌐 {referer}",
                supports_streaming=True,
                progress=tracker.callback
            )

        await status_msg.edit_text(f"✅ Đã lưu thành công **{title}** [{label}] vào Saved Messages!")

    except Exception as e:
        await status_msg.edit_text(f"❌ Lỗi tải file: `{str(e)}`")

    finally:
        for f in file_paths:
            if os.path.exists(f):
                os.remove(f)


@app.on_message(filters.me & filters.command("id"))
async def cmd_get_id(client: Client, message: Message):
    """Lấy ID của Group hiện tại"""
    await message.reply_text(f"🏷 Chat ID của nhóm này là:\n`{message.chat.id}`")


@app.on_message(ALLOWED_CHAT_FILTER & filters.command("save"))
async def cmd_save(client: Client, message: Message):
    """
    Cú pháp: /save <link_m3u8> <link_trang>
    - Nếu có nhiều độ phân giải -> Hiện menu chọn
    - Nếu chỉ có 1 độ phân giải -> Tự động tải luôn
    """
    urls = re.findall(r"https?://[^\s]+", message.text)
    if not urls:
        await message.reply_text("💡 **Cú pháp:** `/save <URL_của_file> <URL_của_trang>`")
        return

    stream_url = urls[0]
    active_referer = urls[1] if len(urls) > 1 else db.get_user_referer(message.from_user.id, stream_url)

    status = await message.reply_text("🔍 **Đang quét các độ phân giải có sẵn từ server...**")
    current_loop = asyncio.get_running_loop()

    try:
        title, formats = await current_loop.run_in_executor(
            None, extract_available_resolutions, stream_url, active_referer
        )

        # TRƯỜNG HỢP 1: Chỉ có 1 chất lượng (hoặc không phân tầng) -> AUTO TẢI LUÔN
        if len(formats) <= 1:
            format_id = formats[0]["format_id"] if len(formats) == 1 else None
            label = formats[0]["resolution"] if len(formats) == 1 else "Mặc định"
            await status.edit_text(f"⚡ Phát hiện 1 chất lượng duy nhất (**{label}**). Đang tự động tải...")
            await execute_download_and_upload(client, status, stream_url, active_referer, format_id, label)
            return

        # TRƯỜNG HỢP 2: Có nhiều chất lượng -> LƯU VÀO HÀNG ĐỢI VÀ HIỆN MENU CHỌN
        PENDING_TASKS[message.chat.id] = {
            "stream_url": stream_url,
            "referer": active_referer,
            "formats": formats,
            "title": title
        }

        lines = [f"🎬 **{title}**\n", "📊 **Nguồn có nhiều độ phân giải, hãy chọn:**\n"]
        for idx, f in enumerate(formats, start=1):
            size_str = f" (~{f['est_size_mb']} MB)" if f['est_size_mb'] > 0 else ""
            lines.append(f"**[{idx}]** `{f['resolution']}`{size_str}")

        lines.append("\n👉 Gõ lệnh để tải: `/get <số>` (Ví dụ: `/get 1`)")
        await status.edit_text("\n".join(lines))

    except Exception as e:
        await status.edit_text(f"❌ Lỗi quét server: `{str(e)}`")


@app.on_message(ALLOWED_CHAT_FILTER & filters.command("get"))
async def cmd_download_selected(client: Client, message: Message):
    """Tải độ phân giải được chọn theo thứ tự menu"""
    chat_id = message.chat.id
    if chat_id not in PENDING_TASKS:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi lệnh `/save` trước.")
        return

    if len(message.command) < 2:
        await message.reply_text("💡 **Cú pháp:** `/get <số>` (Ví dụ: `/get 1`)")
        return

    task = PENDING_TASKS[chat_id]
    selection = message.command[1].strip()

    try:
        choice_idx = int(selection) - 1
        formats = task.get("formats", [])
        if choice_idx < 0 or choice_idx >= len(formats):
            await message.reply_text("❌ Số lựa chọn không hợp lệ!")
            return
        format_id = formats[choice_idx]["format_id"]
        selected_label = formats[choice_idx]["resolution"]
    except ValueError:
        await message.reply_text("❌ Vui lòng nhập số hợp lệ.")
        return

    status = await message.reply_text(f"⏳ Đang kết nối tải bản **{selected_label}**...")
    
    # Thực hiện tải với tiến trình thời gian thực
    await execute_download_and_upload(
        client, status, task["stream_url"], task["referer"], format_id, selected_label
    )
    PENDING_TASKS.pop(chat_id, None)


if __name__ == "__main__":
    print("Userbot is running and locked to Control Group...")
    app.run()