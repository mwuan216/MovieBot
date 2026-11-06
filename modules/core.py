import os
import asyncio

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
import logging
import pyrogram.utils
from pyrogram import Client, filters
from pyrogram.enums import ParseMode

import config
import db

# Vá lỗi giới hạn peer ID của Pyrogram: mở rộng MIN_CHANNEL_ID để hỗ trợ Supergroup 64-bit (-100...)
pyrogram.utils.MIN_CHANNEL_ID = -10099999999999
pyrogram.utils.MAX_CHANNEL_ID = -1000000000000
pyrogram.utils.MIN_CHAT_ID = -999999999999

logger = logging.getLogger("MovieBot")

# Khởi tạo database
db.init_db()

# Kích hoạt bộ tăng tốc Fast Upload đa luồng Media DC (3 Sessions x 4 Workers = 12 luồng song song)
from modules.fast_uploader import apply_fast_upload_patch
apply_fast_upload_patch()

# Dual-Engine Clients:
# 1. bot: Telegram Bot tạo từ BotFather
bot = Client(
    config.BOT_SESSION_NAME,
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    parse_mode=ParseMode.HTML,
    workers=16,
    max_concurrent_transmissions=4,
    sleep_threshold=60
)

# 2. user: Userbot MTProto
user = Client(
    config.USERBOT_SESSION_NAME,
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    parse_mode=ParseMode.HTML,
    workers=10,
    max_concurrent_transmissions=4,
    sleep_threshold=120
)

CONTROL_CHATS = [-1004495574377, config.CONTROL_GROUP_ID]
ALLOWED_GROUP_FILTER = filters.chat(CONTROL_CHATS) & ~filters.bot

# Cấu hình tải đồng thời (Tuần tự 1 job hoặc Song song 2 jobs)
DEFAULT_CONCURRENT_DOWNLOADS = 2

def get_max_concurrent_downloads() -> int:
    """Lấy số lượng job tải đồng thời được cấu hình trong database"""
    try:
        return db.get_concurrency_limit()
    except Exception:
        return DEFAULT_CONCURRENT_DOWNLOADS

MAX_CONCURRENT_DOWNLOADS = 2
UPLOAD_LOCK = asyncio.Lock()
QUEUE_NOTIFY_EVENT = asyncio.Event()

ACTIVE_JOBS = {}       # job_id -> DownloadJob
ALL_JOBS = {}          # job_id -> DownloadJob

# TTL Cache đơn giản để lưu trữ context sniffer
class TTLCache(dict):
    def __init__(self, max_size: int = 100, ttl_seconds: float = 3600.0):
        super().__init__()
        self.max_size = max_size
        self.ttl = ttl_seconds
        self._timestamps = {}

    def __setitem__(self, key, value):
        import time
        now = time.time()
        if len(self) >= self.max_size and key not in self:
            oldest_key = min(self._timestamps, key=self._timestamps.get, default=None)
            if oldest_key is not None:
                self.pop(oldest_key, None)
                self._timestamps.pop(oldest_key, None)
        super().__setitem__(key, value)
        self._timestamps[key] = now

    def __getitem__(self, key):
        import time
        val = super().__getitem__(key)
        if time.time() - self._timestamps.get(key, 0) > self.ttl:
            self.pop(key, None)
            self._timestamps.pop(key, None)
            raise KeyError(key)
        return val

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def pop(self, key, default=None):
        self._timestamps.pop(key, None)
        return super().pop(key, default)


SNIFFED_TASKS = TTLCache(max_size=100, ttl_seconds=3600)
SNIFFED_TASKS_BY_MSG = TTLCache(max_size=300, ttl_seconds=3600)

