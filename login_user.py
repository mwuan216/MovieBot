import os
import sys

if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import asyncio
from pyrogram import Client
import config

SESSION_NAME = config.USERBOT_SESSION_NAME

print("=" * 50, flush=True)
print(f"   DANG NHAP TELEGRAM USERBOT ({SESSION_NAME})", flush=True)
print("=" * 50, flush=True)

# Xoa session cu bi revoke neu con ton tai
for ext in ["", "-journal", "-shm", "-wal"]:
    sfile = f"{SESSION_NAME}.session{ext}"
    if os.path.exists(sfile):
        try:
            os.remove(sfile)
            print(f"[-] Da xoa file session cu: {sfile}", flush=True)
        except Exception as e:
            print(f"[!] Canh bao khong the xoa {sfile}: {e}", flush=True)

app = Client(
    SESSION_NAME,
    api_id=config.API_ID,
    api_hash=config.API_HASH
)

async def main():
    async with app:
        me = await app.get_me()
        print("\n" + "=" * 50, flush=True)
        print("  [+] DANG NHAP USERBOT THANH CONG!", flush=True)
        print(f"  - Ten: {me.first_name} {me.last_name or ''}", flush=True)
        print(f"  - ID: {me.id}", flush=True)
        print(f"  - Username: @{me.username or 'None'}", flush=True)
        print(f"  - So dien thoai: +{me.phone_number or 'An'}", flush=True)
        print("=" * 50, flush=True)

if __name__ == "__main__":
    try:
        app.run(main())
    except Exception as e:
        print(f"\n[-] Loi khi dang nhap: {e}", flush=True)
