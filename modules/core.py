import os
import asyncio

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
import logging
import pyrogram.utils
from pyrogram import Client, filters, errors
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
    workers=8,
    max_concurrent_transmissions=2,
    sleep_threshold=60
)

# 2. user: Userbot MTProto
user = Client(
    config.USERBOT_SESSION_NAME,
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    parse_mode=ParseMode.HTML,
    workers=8,
    max_concurrent_transmissions=2,
    sleep_threshold=120
)

CONTROL_CHATS = [-1004495574377, config.CONTROL_GROUP_ID]
ALLOWED_GROUP_FILTER = filters.chat(CONTROL_CHATS) & ~filters.bot

# Cấu hình tải đồng thời (Tuần tự 1 job hoặc Song song 2 jobs)
DEFAULT_CONCURRENT_DOWNLOADS = 1

def get_max_concurrent_downloads() -> int:
    """Lấy số lượng job tải đồng thời được cấu hình trong database"""
    if getattr(config, "STRICT_SEQUENTIAL_MODE", True):
        return 1
    try:
        return db.get_concurrency_limit()
    except Exception:
        return DEFAULT_CONCURRENT_DOWNLOADS

MAX_CONCURRENT_DOWNLOADS = 1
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


async def ensure_userbot_in_chat(chat_id_or_username: int | str) -> bool:
    """
    Đảm bảo tài khoản Userbot có thể resolve và truy cập chat_id_or_username.
    - Nếu là username/link công khai: thử get_chat, nếu chưa join thì join_chat.
    - Nếu là ID số (như -1004495574377) mà Userbot chưa có trong peers / chưa join:
      nhờ Bot tạo invite link và cho Userbot tự động tham gia.
    """
    try:
        await user.get_chat(chat_id_or_username)
        return True
    except Exception as e:
        logger.info(f"[Core] Userbot get_chat({chat_id_or_username}) chưa thành công: {e}. Đang thử tự động tham gia...")

    # Nếu là public username hoặc invite link:
    if isinstance(chat_id_or_username, str) and not str(chat_id_or_username).startswith("-100"):
        try:
            await user.join_chat(chat_id_or_username)
            logger.info(f"[Core] Userbot đã tham gia kênh/nhóm công khai {chat_id_or_username}")
            return True
        except errors.UserAlreadyParticipant:
            return True
        except Exception as join_err:
            logger.warning(f"[Core] Userbot join {chat_id_or_username} thất bại: {join_err}")

    # Cách 1: Cho Userbot tương tác với Bot để Bot nhận diện peer, sau đó Bot add Userbot vào group
    try:
        user_me = await user.get_me()
        bot_me = await bot.get_me()
        if bot_me and getattr(bot_me, "username", None):
            try:
                await user.send_message(f"@{bot_me.username}", "/start")
            except Exception:
                pass
        await bot.add_chat_members(chat_id_or_username, user_me.id)
        logger.info(f"[Core] Bot đã add Userbot ({user_me.id}) vào nhóm {chat_id_or_username} thành công!")
        await user.get_chat(chat_id_or_username)
        return True
    except errors.UserAlreadyParticipant:
        return True
    except Exception as add_err:
        logger.warning(f"[Core] Bot add_chat_members failed: {add_err}, trying invite link...")

    # Gỡ ban nếu Userbot từng bị cấm/kick trong nhóm (khắc phục lỗi Telegram trả về INVITE_HASH_EXPIRED và CHANNEL_INVALID)
    try:
        user_me = await user.get_me()
        await bot.unban_chat_member(chat_id_or_username, user_me.id)
        logger.info(f"[Core] Đã kiểm tra và gỡ cấm (unban) Userbot {user_me.id} trong {chat_id_or_username}")
    except Exception as unban_err:
        logger.debug(f"[Core] Unban note: {unban_err}")

    # Cách 2: Dùng primary invite link hoặc tạo invite link mới từ Bot
    try:
        chat = await bot.get_chat(chat_id_or_username)
        link = getattr(chat, "invite_link", None)
        if not link:
            try:
                link = await bot.export_chat_invite_link(chat_id_or_username)
            except Exception:
                link_obj = await bot.create_chat_invite_link(chat_id_or_username)
                link = getattr(link_obj, "invite_link", None)
        if link:
            logger.warning(f"[Core] Trying join via link: {link}")
            await user.join_chat(link)
            logger.warning(f"[Core] Userbot successfully joined {chat_id_or_username} via link!")
            await user.get_chat(chat_id_or_username)
            return True
    except errors.UserAlreadyParticipant:
        return True
    except Exception as inv_err:
        logger.warning(f"[Core] Không thể cho Userbot join {chat_id_or_username}: {inv_err}")

    return False


async def ensure_userbot_in_destinations():
    """Tự động cho Userbot tham gia các nhóm control và kho phim đích khi khởi động"""
    target_chats = set()
    if config.CONTROL_GROUP_ID:
        target_chats.add(config.CONTROL_GROUP_ID)
    
    topics = db.get_topic_destinations()
    for k in ["movie_group_id", "group_id"]:
        val = topics.get(k)
        if val:
            try:
                target_chats.add(int(val))
            except ValueError:
                target_chats.add(val)
                
    for c_id in target_chats:
        try:
            await ensure_userbot_in_chat(c_id)
        except Exception as e:
            logger.warning(f"[Core] Lỗi kiểm tra Userbot tham gia {c_id}: {e}")


