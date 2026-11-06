import os
import sys
import asyncio
from pyrogram import Client
import config

SESSION_NAME = config.USERBOT_SESSION_NAME

print("==================================================")
print(f"   ĐĂNG NHẬP TELEGRAM USERBOT ({SESSION_NAME})")
print("==================================================")

# Xoá session cũ bị revoke
for ext in ["", "-journal", "-shm", "-wal"]:
    sfile = f"{SESSION_NAME}.session{ext}"
    if os.path.exists(sfile):
        try:
            os.remove(sfile)
            print(f"[-] Đã xóa file session cũ: {sfile}")
        except Exception as e:
            print(f"[!] Cảnh báo không thể xóa {sfile}: {e}")

app = Client(
    SESSION_NAME,
    api_id=config.API_ID,
    api_hash=config.API_HASH
)

async def main():
    async with app:
        me = await app.get_me()
        print("\n==================================================")
        print("  ✅ ĐĂNG NHẬP USERBOT THÀNH CÔNG!")
        print(f"  - Tên: {me.first_name} {me.last_name or ''}")
        print(f"  - ID: {me.id}")
        print(f"  - Username: @{me.username or 'None'}")
        print(f"  - Số điện thoại: +{me.phone_number or 'Ẩn'}")
        print("==================================================")

if __name__ == "__main__":
    try:
        app.run(main())
    except Exception as e:
        print(f"\n❌ Lỗi khi đăng nhập: {e}")
