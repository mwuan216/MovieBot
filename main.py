"""
MovieBot - Modular Telegram Movie Vault & Downloader Bot
Refactored to adhere to the Single Responsibility Principle (SRP).

Architecture Overview:
- modules.logger: RingBuffer stdout/stderr capture & runtime logs
- modules.core: Pyrogram 64-bit ID patches, Bot & User clients, global concurrency primitives
- modules.helpers: Authorization, dynamic keyboards, UI helpers, and auto-delete utilities
- modules.jobs: Pipeline job dataclass, upload tracker, queue dispatcher, and worker loop
- modules.sync_forward: Smart channel sync, forwarder with tag/duration/size filters, message purge (/del)
- modules.cut: Video cut parser and interactive cut handlers
- modules.sniffer_handlers: Sniffer triggers, URL handlers, direct download, and callback router
- modules.antigravity: Antigravity Agentic AI CLI execution & credential sync
- modules.admin: Admin controls, status, cleanup, logs, queue management, /dest, /mode, /cookies
"""
import os
import sys
import shutil
import asyncio
from datetime import datetime

# Python 3.12+ / 3.14+ event loop compatibility for Pyrogram
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

try:
    import psutil
except ImportError:
    psutil = None

import config
from pyrogram import idle, errors
from downloader import format_bytes
from sniffer import cleanup_zombie_playwright_browsers, PlaywrightPool

# 1. Setup logging system
from modules.logger import setup_logging
setup_logging()

# 2. Initialize Core (Pyrogram clients, locks, collections)
from modules.core import bot, user
from modules.helpers import build_reply_keyboard, register_bot_commands
import db
from modules.jobs import queue_worker_loop, resume_persistent_jobs
from modules.antigravity import sync_gemini_creds, ensure_keyring_credential
from modules.api_server import start_api_server

# 3. Register message & callback handlers across all modules
import modules.sync_forward
import modules.cleaner
import modules.sniffer_handlers
import modules.cut
import modules.admin
import modules.antigravity
import modules.crawler_handlers
import modules.pull_handler


async def send_startup_notification(resumed_stats: dict = None):
    """Gửi thông báo ngắn gọn mỗi lần bot khởi động thành công vào kênh điều khiển"""
    try:
        now_str = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

        # Thu thập thông số VPS nhanh gọn
        vps_details = []
        if psutil:
            try:
                cpu_pct = psutil.cpu_percent(interval=0.3)
                mem = psutil.virtual_memory()
                vps_details.append(f"CPU: {cpu_pct}% | RAM: {mem.percent}%")
            except Exception:
                pass

        try:
            _, _, free_b = shutil.disk_usage(config.DOWNLOAD_DIR)
            vps_details.append(f"Ổ trống: {format_bytes(free_b)}")
        except Exception:
            pass

        extra_info = f"\n📊 <code>{' | '.join(vps_details)}</code>" if vps_details else ""
        resumed_text = ""
        if resumed_stats and resumed_stats.get("total", 0) > 0:
            r_tot = resumed_stats["total"]
            r_up = resumed_stats.get("ready_upload", 0)
            r_q = resumed_stats.get("queued", 0)
            resumed_text = (
                f"\n♻️ <b>Khôi phục tự động:</b> <code>{r_tot} tác vụ</code> "
                f"(<code>{r_up}</code> chờ upload ngay, <code>{r_q}</code> trong hàng đợi)"
            )

        text = (
            f"🚀 <b>[MovieBot] Bot đã khởi động thành công!</b> 🟢\n"
            f"⏱ <b>Thời gian:</b> <code>{now_str}</code>"
            f"{extra_info}"
            f"{resumed_text}\n\n"
            f"✨ <i>Hệ thống sẵn sàng nhận link hoặc lệnh điều khiển.</i>"
        )

        target_chat = config.CONTROL_GROUP_ID
        try:
            await bot.send_message(chat_id=target_chat, text=text, reply_markup=build_reply_keyboard())
        except Exception:
            try:
                await user.send_message(chat_id=target_chat, text=text)
            except Exception as e:
                print(f"[Startup Notify Error] {e}", flush=True)

    except Exception as e:
        print(f"[send_startup_notification] {e}", flush=True)


async def _start_client_with_auto_relogin(client, session_name: str, label: str):
    """Khởi động Pyrogram Client, tự động xóa file .session cũ nếu bị đăng xuất (SessionRevoked / AuthKeyUnregistered) để đăng nhập lại"""
    try:
        await client.start()
    except (
        errors.AuthKeyUnregistered,
        errors.SessionRevoked,
        errors.UserDeactivated,
        errors.UserDeactivatedBan,
        errors.AuthKeyDuplicated,
    ) as auth_err:
        print(f"\n[!] Phiên đăng nhập {label} ({session_name}) đã hết hạn hoặc bị đăng xuất ({type(auth_err).__name__}).", flush=True)
        print(f"[*] Đang xóa file session cũ để tiến hành đăng nhập lại...", flush=True)
        try:
            await client.disconnect()
        except Exception:
            pass
        base_dir = os.path.dirname(os.path.abspath(__file__))
        for ext in [".session", ".session-journal", ".session-wal", ".session-shm"]:
            p = os.path.join(base_dir, f"{session_name}{ext}")
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        await client.start()


async def main():
    sync_gemini_creds()
    ensure_keyring_credential()
    print("Dual-Engine Movie Vault is starting with Parallel Download Dispatcher...")
    protected_prefixes = []
    try:
        protected_prefixes = [
            r.get("file_prefix") for r in db.get_all_persistent_jobs()
            if r.get("file_prefix")
        ]
    except Exception:
        pass

    for d in [config.DOWNLOAD_DIR, config.FFMPEG_TEMP_DIR]:
        if os.path.exists(d):
            for item in os.listdir(d):
                if d == config.DOWNLOAD_DIR and protected_prefixes and any(item.startswith(pfx) for pfx in protected_prefixes):
                    continue
                p = os.path.join(d, item)
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except Exception:
                    pass

    cleanup_zombie_playwright_browsers()

    await _start_client_with_auto_relogin(bot, config.BOT_SESSION_NAME, "Bot")
    await _start_client_with_auto_relogin(user, config.USERBOT_SESSION_NAME, "Userbot")
    await register_bot_commands(bot)
    try:
        from modules.core import ensure_userbot_in_destinations
        await ensure_userbot_in_destinations()
    except Exception as e_init_peer:
        print(f"[Init] Lỗi khởi tạo Userbot peer: {e_init_peer}", flush=True)
    resumed_stats = await resume_persistent_jobs()
    if resumed_stats.get("total", 0) > 0:
        print(f"[Auto-Resume] Restored {resumed_stats['total']} unfinished jobs ({resumed_stats['ready_upload']} ready for upload, {resumed_stats['queued']} queued).", flush=True)
    asyncio.create_task(queue_worker_loop())
    asyncio.create_task(start_api_server())
    print("Dual-Engine Movie Vault is fully running (Max 2 Parallel Downloads + Sequential Upload + Movie Streaming API)!")
    await send_startup_notification(resumed_stats)
    await idle()
    await bot.stop()
    await user.stop()
    try:
        await PlaywrightPool.close()
    except Exception:
        pass


if __name__ == "__main__":
    bot.run(main())
