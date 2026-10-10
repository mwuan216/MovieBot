import sys
import os
import re
from urllib.parse import urlparse

if sys.platform.startswith("win"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

import asyncio
import time

from pyrogram import Client, filters
from pyrogram.types import Message
import config
from sniffer import sniff_video_streams
from downloader import download_stream, make_progress_bar

app = Client(
    "my_movie_vault",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    workers=10,             # Tăng workers socket
    max_concurrent_transmissions=6
)

ALLOWED_CHAT_FILTER = filters.me & filters.chat(config.CONTROL_GROUP_ID)
SNIFFED_TASKS = {}


class UploadTracker:
    def __init__(self, message: Message):
        self.message = message
        self.last_update = 0.0

    async def callback(self, current, total):
        now = time.time()
        if now - self.last_update < 4.0 and current != total:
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


async def run_pipeline(client: Client, status_msg: Message, stream_info: dict):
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
            download_stream,
            stream_info["url"],
            stream_info.get("referer", ""),
            stream_info.get("origin", ""),
            stream_info.get("cookie", ""),
            f"web_vid_{status_msg.id}",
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
                caption=f"🎬 **{title}{part_suffix}**\n💾 `{part_size_mb:.1f} MB`\n🌐 {stream_info.get('referer', '')}",
                supports_streaming=True,
                progress=tracker.callback
            )

        await status_msg.edit_text(
            f"✅ Đã lưu thành công **{title}** vào Saved Messages!\n"
            f"💡 Phiên quét vẫn được lưu. Bạn có thể gõ tiếp `/get <số>` để tải luồng khác."
        )

    except Exception as e:
        import traceback
        full_tb = traceback.format_exc()
        # Lấy dòng thông báo chi tiết nhất từ traceback
        lines = [line.strip() for line in full_tb.splitlines() if line.strip()]
        error_detail = lines[-1] if lines else repr(e)
        if len(lines) >= 2:
            error_detail = f"{lines[-2]}\n{lines[-1]}"

        # Loại bỏ mã màu ANSI
        clean_err = re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', error_detail)

        await status_msg.edit_text(
            f"❌ **Luồng này lỗi:**\n`{clean_err[:350]}`\n\n"
            f"👉 Bạn có thể thử gõ tiếp `/get <số_khác>` trong danh sách."
        )

    finally:
        for f in file_paths:
            if os.path.exists(f):
                os.remove(f)


@app.on_message(filters.me & filters.command("id"))
async def cmd_get_id(client: Client, message: Message):
    await message.reply_text(f"🏷 Chat ID:\n`{message.chat.id}`")


@app.on_message(ALLOWED_CHAT_FILTER & filters.command("cancel"))
async def cmd_cancel(client: Client, message: Message):
    chat_id = message.chat.id
    if chat_id in SNIFFED_TASKS:
        SNIFFED_TASKS.pop(chat_id, None)
        await message.reply_text("🗑 **Đã hủy phiên quét hiện tại.**")
    else:
        await message.reply_text("ℹ️ Không có phiên quét nào đang hoạt động.")


@app.on_message(ALLOWED_CHAT_FILTER & filters.command("save"))
async def cmd_save(client: Client, message: Message):
    chat_id = message.chat.id
    urls = re.findall(r"https?://[^\s]+", message.text)
    if not urls:
        await message.reply_text("💡 Cú pháp: `/save <URL_trang_web_chứa_video>`")
        return

    if chat_id in SNIFFED_TASKS:
        SNIFFED_TASKS.pop(chat_id, None)

    page_url = urls[0]
    status = await message.reply_text("🌐 **Đang mở trình duyệt và bắt luồng video...**")

    streams = await sniff_video_streams(page_url)

    if not streams:
        await status.edit_text("❌ Không tìm thấy luồng phát khả dụng nào.")
        return

    if len(streams) == 1:
        await status.edit_text("⚡ Tìm thấy 1 luồng duy nhất. Bắt đầu tải ngay...")
        await run_pipeline(client, status, streams[0])
        return

    SNIFFED_TASKS[chat_id] = {
        "page_url": page_url,
        "streams": streams
    }

    lines = ["🎬 **Tìm thấy các luồng video sau:**\n"]
    for idx, s in enumerate(streams, start=1):
        parsed = urlparse(s['url'])
        filename = parsed.path.split('/')[-1] or "stream"
        lines.append(f"**[{idx}]** `{s['type']}` — `{filename[:35]}`")

    lines.append("\n👉 Gõ `/get <số>` để tải hoặc `/cancel` để hủy bỏ.")
    await status.edit_text("\n".join(lines))


@app.on_message(ALLOWED_CHAT_FILTER & filters.command("get"))
async def cmd_get(client: Client, message: Message):
    chat_id = message.chat.id
    if chat_id not in SNIFFED_TASKS:
        await message.reply_text("⚠️ Chưa có phiên quét nào. Hãy gửi `/save <URL_trang_web>` trước.")
        return

    if len(message.command) < 2:
        await message.reply_text("💡 Cú pháp: `/get <số>`")
        return

    task = SNIFFED_TASKS[chat_id]
    try:
        idx = int(message.command[1].strip()) - 1
        streams = task["streams"]
        if idx < 0 or idx >= len(streams):
            await message.reply_text(f"❌ Số không hợp lệ (Chỉ từ 1 đến {len(streams)})!")
            return
        selected = streams[idx]
    except ValueError:
        await message.reply_text("❌ Vui lòng nhập số hợp lệ.")
        return

    status = await message.reply_text(f"⏳ Đang kết nối luồng **[{idx + 1}]**...")
    await run_pipeline(client, status, selected)


if __name__ == "__main__":
    print("Userbot is running...")
    app.run()