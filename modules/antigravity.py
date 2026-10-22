import os
import sys
import time
import html
import shutil
import asyncio
import subprocess
from pyrogram import Client, filters
from pyrogram.types import Message

import config
from downloader import format_duration
from modules.core import bot, ALLOWED_GROUP_FILTER
from modules.helpers import is_authorized_admin, build_reply_keyboard

ANTIGRAVITY_LOCK = asyncio.Lock()

# Antigravity CLI path resolution (Windows & Linux)
AGY_PATH = None
for _agy_cand in [
    os.path.expanduser("~/.gemini/bin/agy"),
    r"C:\Users\Administrator\.gemini\bin\agy.exe",
    shutil.which("agy")
]:
    if _agy_cand and os.path.exists(_agy_cand):
        AGY_PATH = _agy_cand
        break


def sync_gemini_creds():
    """Đảm bảo token và cấu hình OAuth được đồng bộ nếu chạy trên Windows Service"""
    if os.name != "nt":
        return
    src = r"C:\Users\Administrator\.gemini"
    dst = r"C:\Windows\system32\config\systemprofile\.gemini"
    if os.path.exists(src):
        os.makedirs(dst, exist_ok=True)
        for fname in ["oauth_creds.json", "google_accounts.json", "projects.json", "installation_id", "antigravity_token.json"]:
            s_file = os.path.join(src, fname)
            d_file = os.path.join(dst, fname)
            if os.path.exists(s_file):
                try:
                    shutil.copy2(s_file, d_file)
                except Exception:
                    pass


def ensure_keyring_credential():
    """
    Windows Credential Manager (wincred) lưu token Antigravity dưới target 'gemini:antigravity'
    theo từng tài khoản Windows riêng biệt. Chỉ kích hoạt trên Windows.
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.windll.advapi32

        class CRED_READ(ctypes.Structure):
            _fields_ = [
                ('Flags', wintypes.DWORD),
                ('Type', wintypes.DWORD),
                ('TargetName', wintypes.LPWSTR),
                ('Comment', wintypes.LPWSTR),
                ('LastWritten', wintypes.FILETIME),
                ('CredentialBlobSize', wintypes.DWORD),
                ('CredentialBlob', ctypes.POINTER(ctypes.c_char)),
                ('Persist', wintypes.DWORD),
                ('AttributeCount', wintypes.DWORD),
                ('Attributes', ctypes.c_void_p),
                ('TargetAlias', wintypes.LPWSTR),
                ('UserName', wintypes.LPWSTR),
            ]

        pcred = ctypes.POINTER(CRED_READ)()
        if advapi32.CredReadW('gemini:antigravity', 1, 0, ctypes.byref(pcred)):
            advapi32.CredFree(pcred)
            return True

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ('Flags', wintypes.DWORD),
                ('Type', wintypes.DWORD),
                ('TargetName', wintypes.LPWSTR),
                ('Comment', wintypes.LPWSTR),
                ('LastWritten', wintypes.FILETIME),
                ('CredentialBlobSize', wintypes.DWORD),
                ('CredentialBlob', ctypes.c_char_p),
                ('Persist', wintypes.DWORD),
                ('AttributeCount', wintypes.DWORD),
                ('Attributes', ctypes.c_void_p),
                ('TargetAlias', wintypes.LPWSTR),
                ('UserName', wintypes.LPWSTR),
            ]

        token_paths = [
            r'C:\Windows\system32\config\systemprofile\.gemini\antigravity_token.json',
            r'C:\Users\Administrator\.gemini\antigravity_token.json'
        ]
        data = None
        for p in token_paths:
            if os.path.exists(p):
                try:
                    with open(p, 'rb') as f:
                        data = f.read()
                    if data:
                        break
                except Exception:
                    pass

        if not data:
            return False

        cred = CREDENTIAL()
        cred.Flags = 0
        cred.Type = 1
        cred.TargetName = 'gemini:antigravity'
        cred.Comment = 'Antigravity OAuth Token'
        cred.CredentialBlobSize = len(data)
        cred.CredentialBlob = data
        cred.Persist = 2
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = 'antigravity'

        return bool(advapi32.CredWriteW(ctypes.byref(cred), 0))
    except Exception as e:
        print(f"Error ensuring keyring credential: {e}")
        return False


@bot.on_message(ALLOWED_GROUP_FILTER & filters.command(["anti", "antigravity"]))
async def cmd_antigravity(client: Client, message: Message):
    """
    Kích hoạt Google Antigravity Agentic AI trực tiếp từ Telegram:
    Nhận prompt -> Tự động đọc codebase, viết code, sửa lỗi -> Kiểm tra cú pháp -> Tự động khởi động lại bot.
    """
    sender_id = message.from_user.id if message.from_user else None
    if sender_id and not is_authorized_admin(sender_id):
        await message.reply_text("⛔ <b>Bạn không có quyền sử dụng lệnh quản trị AI này.</b>")
        return

    if len(message.command) < 2:
        await message.reply_text(
            "🧠 <b>ANTIGRAVITY AI CODING ASSISTANT</b> 🚀\n"
            "──────────────────────\n"
            "💡 <b>Tính năng:</b> Ra lệnh cho Antigravity AI tự động đọc codebase, lập trình tính năng mới, sửa lỗi và cập nhật trực tiếp trên VPS!\n\n"
            "📝 <b>Cú pháp:</b>\n"
            "<code>/anti &lt;yêu cầu nâng cấp / sửa lỗi / thay đổi tính năng&gt;</code>\n\n"
            "🔍 <b>Ví dụ:</b>\n"
            "• <code>/anti Thêm lệnh /ping để kiểm tra độ trễ bot</code>\n"
            "• <code>/anti Sửa bộ lọc tiêu đề để thêm các tag mới</code>\n"
            "• <code>/anti Thêm thông tin CPU vào tin nhắn hoàn thành</code>",
            reply_markup=build_reply_keyboard()
        )
        return

    if not AGY_PATH or not os.path.exists(AGY_PATH):
        await message.reply_text("❌ Không tìm thấy công cụ Antigravity CLI (agy.exe) tại đường dẫn hệ thống VPS.")
        return

    if ANTIGRAVITY_LOCK.locked():
        await message.reply_text("⏳ Antigravity đang xử lý một tác vụ lập trình khác. Vui lòng chờ phiên hiện tại hoàn thành!")
        return

    prompt = message.text.split(None, 1)[1].strip()

    status_msg = await message.reply_text(
        f"🤖 <b>[Antigravity AI Coder] Đã tiếp nhận yêu cầu!</b>\n"
        f"📝 <b>Yêu cầu:</b> <code>{html.escape(prompt[:250])}</code>\n\n"
        f"⏳ Antigravity đang phân tích codebase và thực thi (Cấp full quyền sửa code, không giới hạn timeout)..."
    )

    async with ANTIGRAVITY_LOCK:
        start_time = time.time()
        try:
            sync_gemini_creds()
            ensure_keyring_credential()

            admin_env = os.environ.copy()
            admin_env["USERPROFILE"] = r"C:\Users\Administrator"
            admin_env["HOME"] = r"C:\Users\Administrator"
            admin_env["HOMEPATH"] = r"\Users\Administrator"
            admin_env["HOMEDRIVE"] = "C:"
            admin_env["USERNAME"] = "Administrator"
            admin_env["APPDATA"] = r"C:\Users\Administrator\AppData\Roaming"
            admin_env["LOCALAPPDATA"] = r"C:\Users\Administrator\AppData\Local"
            admin_env["PATH"] = r"C:\Users\Administrator\.gemini\bin;" + admin_env.get("PATH", "")

            full_prompt = (
                "You are an automated software engineer maintaining this Telegram MovieBot project.\n"
                "USER INSTRUCTION / BUG REPORT / FEATURE REQUEST:\n"
                f"{prompt}\n\n"
                "CRITICAL REQUIREMENTS:\n"
                "1. If the user reports an issue or requests a code change/feature/investigation, you must directly inspect AND EDIT/MODIFY the codebase files (e.g. sniffer.py, main.py, downloader.py, config.py, db.py) using file editing tools to solve it.\n"
                "2. Do NOT just explain or investigate without applying code fixes. The user expects actual code changes applied to the repository files unless they explicitly state 'do not modify code'.\n"
                "3. Clean up any temporary scratch files you created before finishing.\n"
                "4. Ensure your changes compile and have no syntax errors."
            )

            proc = await asyncio.create_subprocess_exec(
                AGY_PATH, "-p", full_prompt,
                "--dangerously-skip-permissions",
                "--mode", "accept-edits",
                cwd=config.BASE_DIR,
                env=admin_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            stdout_data, stderr_data = await proc.communicate()

            elapsed = time.time() - start_time
            out_str = stdout_data.decode("utf-8", errors="ignore").strip()
            err_str = stderr_data.decode("utf-8", errors="ignore").strip()

            if proc.returncode != 0:
                err_detail = err_str or out_str or "Unknown error"
                await status_msg.edit_text(
                    f"❌ <b>[Antigravity] Xảy ra sự cố khi thực thi (Mã lỗi {proc.returncode}):</b>\n"
                    f"<code>{html.escape(err_detail[:1500])}</code>"
                )
                return

            clean_summary = out_str or err_str or "Đã hoàn thành yêu cầu từ Antigravity."
            if len(clean_summary) > 2500:
                clean_summary = clean_summary[:1200] + "\n...\n" + clean_summary[-1200:]

            git_proc = await asyncio.create_subprocess_exec(
                "git", "status", "--porcelain",
                cwd=config.BASE_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            g_out, _ = await git_proc.communicate()
            changed_lines = [line.strip() for line in g_out.decode("utf-8", errors="ignore").splitlines() if line.strip()]

            if not changed_lines:
                await status_msg.edit_text(
                    f"ℹ️ <b>[Antigravity] Kết quả phản hồi (Không có file code nào bị thay đổi):</b>\n"
                    f"⏱ Thời gian: <code>{format_duration(elapsed)}</code>\n\n"
                    f"📋 <b>Chi tiết:</b>\n"
                    f"<code>{html.escape(clean_summary)}</code>\n\n"
                    f"<i>Lưu ý: Do không có file code nào thay đổi, bot giữ nguyên và không khởi động lại.</i>"
                )
                return

            py_bin = sys.executable
            for cand_py in [
                os.path.join(config.BASE_DIR, "venv", "Scripts", "python.exe"),
                os.path.join(config.BASE_DIR, "venv", "bin", "python"),
                os.path.join(config.BASE_DIR, "venv", "bin", "python3"),
            ]:
                if os.path.exists(cand_py):
                    py_bin = cand_py
                    break

            compile_proc = await asyncio.create_subprocess_exec(
                py_bin, "-m", "py_compile", "main.py", "sniffer.py", "downloader.py", "db.py", "config.py",
                cwd=config.BASE_DIR,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            c_out, c_err = await compile_proc.communicate()

            if compile_proc.returncode != 0:
                syntax_err = c_err.decode("utf-8", errors="ignore").strip()
                await status_msg.edit_text(
                    f"⚠️ <b>[Antigravity] Đã sửa code nhưng phát hiện LỖI CÚ PHÁP:</b>\n"
                    f"<code>{html.escape(syntax_err[:1200])}</code>\n\n"
                    f"🛑 Bot <b>KHÔNG</b> khởi động lại để tránh hỏng dịch vụ. Hãy gửi tiếp lệnh: <code>/anti Sửa lỗi cú pháp trên</code> để Antigravity khắc phục."
                )
                return

            changed_files_desc = "\n".join([f"• <code>{html.escape(c)}</code>" for c in changed_lines[:8]])
            if len(changed_lines) > 8:
                changed_files_desc += f"\n• <i>...và {len(changed_lines) - 8} thay đổi khác</i>"

            safe_summary = clean_summary[:1200] if len(clean_summary) > 1200 else clean_summary

            try:
                await status_msg.edit_text(
                    f"🎉 <b>[Antigravity] Đã sửa đổi và cập nhật code thành công!</b>\n"
                    f"⏱ Thời gian thực thi: <code>{format_duration(elapsed)}</code>\n\n"
                    f"📁 <b>Các file đã sửa đổi:</b>\n"
                    f"{changed_files_desc}\n\n"
                    f"📋 <b>Tóm tắt từ Antigravity:</b>\n"
                    f"<code>{html.escape(safe_summary)}</code>\n\n"
                    f"🔄 <b>Dịch vụ MovieBot đang tự động khởi động lại để áp dụng phiên bản mới...</b>"
                )
            except Exception:
                pass

            if os.name == "nt":
                restart_script = (
                    "Start-Sleep -Seconds 2; "
                    "try { Restart-Service -Name 'MovieBot' -Force -ErrorAction SilentlyContinue } catch {}"
                )
                try:
                    subprocess.Popen(
                        ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", restart_script],
                        cwd=config.BASE_DIR,
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                except Exception:
                    pass
            else:
                linux_restart_script = "sleep 2 && (systemctl restart moviebot || systemctl --user restart moviebot || pkill -f 'python.*main.py')"
                try:
                    subprocess.Popen(
                        ["sh", "-c", linux_restart_script],
                        cwd=config.BASE_DIR,
                        start_new_session=True
                    )
                except Exception:
                    pass

            asyncio.get_event_loop().call_later(2.5, lambda: os._exit(0))

        except Exception as e:
            await status_msg.edit_text(f"❌ <b>Lỗi hệ thống khi gọi Antigravity:</b>\n<code>{html.escape(str(e))}</code>")

