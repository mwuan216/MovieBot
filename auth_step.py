import sys
import json
import asyncio
from pyrogram import Client
from pyrogram.errors import SessionPasswordNeeded, PhoneCodeInvalid, PasswordHashInvalid
import config

SESSION_NAME = config.USERBOT_SESSION_NAME
TMP_AUTH_FILE = "auth_state.json"

async def send_code_step(phone: str):
    import os
    for ext in ["", "-journal", "-shm", "-wal"]:
        sfile = f"{SESSION_NAME}.session{ext}"
        if os.path.exists(sfile):
            try:
                os.remove(sfile)
            except Exception:
                pass

    app = Client(SESSION_NAME, api_id=config.API_ID, api_hash=config.API_HASH)
    await app.connect()
    try:
        sent = await app.send_code(phone)
        state = {
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
            "type": str(sent.type)
        }
        with open(TMP_AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        print(f"SUCCESS: Mã OTP đã được gửi đến Telegram của {phone}")
    finally:
        await app.disconnect()

async def verify_code_step(code: str, password: str = None):
    import os
    if not os.path.exists(TMP_AUTH_FILE):
        print("ERROR: Không tìm thấy phiên xác thực đang chờ. Hãy gửi số điện thoại trước.")
        return

    with open(TMP_AUTH_FILE, "r", encoding="utf-8") as f:
        state = json.load(f)

    phone = state["phone"]
    phone_code_hash = state["phone_code_hash"]

    app = Client(SESSION_NAME, api_id=config.API_ID, api_hash=config.API_HASH)
    await app.connect()
    try:
        try:
            signed_in = await app.sign_in(phone, phone_code_hash, code)
        except SessionPasswordNeeded:
            if not password:
                print("NEED_PASSWORD: Tài khoản có bật xác minh 2 bước (2FA). Vui lòng nhập mật khẩu 2FA.")
                return
            signed_in = await app.check_password(password)

        me = await app.get_me()
        print(f"SUCCESS: Đăng nhập thành công tài khoản {me.first_name} (@{me.username or me.id})!")
        if os.path.exists(TMP_AUTH_FILE):
            os.remove(TMP_AUTH_FILE)
    except Exception as e:
        print(f"ERROR: {e}")
    finally:
        await app.disconnect()

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python auth_step.py send <phone> | verify <code> [password]")
        sys.exit(1)

    cmd = sys.argv[1].lower()
    if cmd == "send":
        phone_num = sys.argv[2].strip()
        asyncio.run(send_code_step(phone_num))
    elif cmd == "verify":
        c = sys.argv[2].strip()
        pwd = sys.argv[3].strip() if len(sys.argv) > 3 else None
        asyncio.run(verify_code_step(c, pwd))
