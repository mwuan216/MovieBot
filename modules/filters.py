"""
MovieBot - Message & Query Filter Engine
Provides parsing, inspection, and matching utilities for Telegram messages,
time/size/tag constraints, and chat targets.
"""
import re
from pyrogram.types import Message


def get_message_duration(msg: Message) -> int:
    """Lấy thời lượng video/audio từ Message (tính bằng giây)"""
    if not msg:
        return 0
    if msg.video and getattr(msg.video, "duration", None):
        return int(msg.video.duration)
    if msg.audio and getattr(msg.audio, "duration", None):
        return int(msg.audio.duration)
    if msg.voice and getattr(msg.voice, "duration", None):
        return int(msg.voice.duration)
    if msg.animation and getattr(msg.animation, "duration", None):
        return int(msg.animation.duration)
    if msg.video_note and getattr(msg.video_note, "duration", None):
        return int(msg.video_note.duration)
    if msg.document:
        for attr in getattr(msg.document, "attributes", []) or []:
            dur = getattr(attr, "duration", None)
            if dur:
                return int(dur)
    return 0


def get_message_file_size(msg: Message) -> int:
    """Lấy dung lượng file của Message (bytes)"""
    if not msg:
        return 0
    if msg.video and getattr(msg.video, "file_size", None):
        return int(msg.video.file_size)
    if msg.document and getattr(msg.document, "file_size", None):
        return int(msg.document.file_size)
    return 0


def get_message_topic_id(msg: Message) -> int | None:
    """Lấy Topic ID (thread ID) của tin nhắn trong Supergroup forum"""
    if not msg:
        return None
    top_id = getattr(msg, "reply_to_top_message_id", None)
    if top_id:
        return top_id
    reply_id = getattr(msg, "reply_to_message_id", None)
    if reply_id:
        return reply_id
    return None


def is_video_message(msg: Message) -> bool:
    """Kiểm tra tin nhắn có phải là video hoặc phim (kể cả file phim định dạng document)"""
    if not msg:
        return False
    if msg.video:
        return True
    if msg.document:
        mime = (msg.document.mime_type or "").lower()
        fname = (msg.document.file_name or "").lower()
        if mime.startswith("video/") or mime in ["application/x-matroska", "application/x-mkv"]:
            return True
        video_exts = (".mp4", ".mkv", ".webm", ".avi", ".mov", ".flv", ".ts", ".wmv", ".m4v", ".3gp")
        if any(fname.endswith(ext) for ext in video_exts):
            return True
    return False


def message_matches_tags(msg: Message, tags: list[str]) -> bool:
    """Kiểm tra tin nhắn có chứa các tag / keyword yêu cầu không"""
    if not tags:
        return True

    parts = []
    if msg.caption:
        parts.append(msg.caption)
    if msg.text:
        parts.append(msg.text)
    if msg.document and getattr(msg.document, "file_name", None):
        parts.append(msg.document.file_name)
    if msg.video and getattr(msg.video, "file_name", None):
        parts.append(msg.video.file_name)

    full_text = " ".join(parts).lower()
    if not full_text:
        return False

    for tag in tags:
        clean_tag = tag.lower().strip()
        if not clean_tag:
            continue
        tag_no_hash = clean_tag.lstrip("#")
        tag_with_hash = f"#{tag_no_hash}"

        if clean_tag in full_text or tag_with_hash in full_text or tag_no_hash in full_text:
            return True

    return False


def message_matches_keywords(msg: Message, keywords: list[str]) -> bool:
    """
    Kiểm tra tin nhắn có chứa các từ khóa yêu cầu không (contain match).
    Hỗ trợ tìm kiếm không phân biệt hoa thường trong:
      - msg.caption (phụ đề / mô tả bài đăng)
      - msg.text (văn bản tin nhắn)
      - msg.video.file_name (tên file video)
      - msg.document.file_name (tên file document)
    Không bắt buộc phải có dấu thăng (#) - tìm kiếm chuỗi con (contains).
    """
    if not keywords:
        return True

    parts = []
    if msg.caption:
        parts.append(msg.caption)
    if msg.text:
        parts.append(msg.text)
    if msg.document and getattr(msg.document, "file_name", None):
        parts.append(msg.document.file_name)
    if msg.video and getattr(msg.video, "file_name", None):
        parts.append(msg.video.file_name)

    full_text = " ".join(parts).lower()
    if not full_text:
        return False

    for kw in keywords:
        clean_kw = kw.lower().strip()
        if not clean_kw:
            continue

        # Nếu có dấu phẩy: logic OR (vd: 'vietsub,thuyetminh')
        if "," in clean_kw:
            sub_kws = [k.strip() for k in clean_kw.split(",") if k.strip()]
            if not any((k in full_text or k.lstrip("#") in full_text) for k in sub_kws):
                return False
        else:
            clean_no_hash = clean_kw.lstrip("#")
            clean_with_hash = f"#{clean_no_hash}"
            if clean_kw not in full_text and clean_no_hash not in full_text and clean_with_hash not in full_text:
                return False

    return True


def extract_tags_only_caption(raw_text: str) -> str:
    """
    Trích xuất chỉ giữ lại các tag / hashtag từ caption của tin nhắn gốc.
    Xóa sạch 100% nội dung quảng cáo, liên kết, mô tả gốc.
    """
    if not raw_text:
        return ""

    # 1. Tìm tất cả các #hashtag có sẵn trong bài đăng gốc (bao gồm cả Unicode tiếng Việt)
    found_tags = re.findall(r'#[\w\u00C0-\u1EF9]+', raw_text)

    unique_tags = []
    seen = set()
    for t in found_tags:
        t_clean = t.strip()
        t_lower = t_clean.lower()
        if t_lower not in seen and len(t_clean) > 1:
            seen.add(t_lower)
            unique_tags.append(t_clean)

    if unique_tags:
        return " ".join(unique_tags)

    # 2. Nếu không có hashtag dạng #tag, kiểm tra mã phim (vd: SSIS-123, FC2-PPV-123)
    code_match = re.search(r'\b([A-Za-z0-9]+-[A-Za-z0-9]+-\d+|[A-Za-z]{2,6}-\d{2,6}|FC2[-_]PPV[-_]\d+)\b', raw_text, re.IGNORECASE)
    if code_match:
        code_tag = f"#{code_match.group(1).upper().replace('-', '_')}"
        return code_tag

    return ""


def _unit_to_seconds(val: float, unit: str) -> int:
    unit = (unit or "m").lower()
    if unit in ["h", "gio", "hour", "hours"]:
        return int(val * 3600)
    elif unit in ["s", "sec", "giay"]:
        return int(val)
    else:  # p, m, min, phut
        return int(val * 60)


def _unit_to_bytes(val: float, unit: str) -> int:
    u = unit.lower()
    if u in ["g", "gb"]:
        return int(val * 1024 * 1024 * 1024)
    elif u in ["m", "mb"]:
        return int(val * 1024 * 1024)
    elif u in ["k", "kb"]:
        return int(val * 1024)
    return int(val)


def parse_time_filter(arg: str):
    """
    Phân tích chuỗi filter thời lượng:
    >15p, >15m, <60p, >=15p, 15p-60p, dur:>15m, min:15p, max:60p...
    Trả về: (min_sec, max_sec) hoặc None
    """
    arg = arg.strip()
    if arg.lower().startswith(("dur:", "duration:", "time:")):
        arg = arg.split(":", 1)[1].strip()

    m_range = re.match(r"^(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?\s*-\s*(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", arg, re.IGNORECASE)
    if m_range:
        v1, u1, v2, u2 = m_range.groups()
        s1 = _unit_to_seconds(float(v1), u1 or "m")
        s2 = _unit_to_seconds(float(v2), u2 or u1 or "m")
        return min(s1, s2), max(s1, s2)

    if arg.lower().startswith("min:"):
        val_str = arg[4:].strip().lstrip(">= ").lstrip("> ")
        m = re.match(r"^(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", val_str, re.IGNORECASE)
        if m:
            return _unit_to_seconds(float(m.group(1)), m.group(2) or "m"), None
    if arg.lower().startswith("max:"):
        val_str = arg[4:].strip().lstrip("<= ").lstrip("< ")
        m = re.match(r"^(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", val_str, re.IGNORECASE)
        if m:
            return None, _unit_to_seconds(float(m.group(1)), m.group(2) or "m")

    m_op = re.match(r"^(>=|>|<=|<)(\d+(?:\.\d+)?)(p|m|min|phut|h|s|sec)?$", arg, re.IGNORECASE)
    if m_op:
        op, val, unit = m_op.groups()
        sec = _unit_to_seconds(float(val), unit or "m")
        if op in [">", ">="]:
            return sec, None
        else:
            return None, sec

    return None


def parse_size_filter(arg: str):
    """
    Phân tích chuỗi filter dung lượng:
    >100mb, <2gb, size:>500m...
    Trả về: (min_bytes, max_bytes) hoặc None
    """
    arg = arg.strip()
    if arg.lower().startswith("size:"):
        arg = arg[5:].strip()

    m_op = re.match(r"^(>=|>|<=|<)(\d+(?:\.\d+)?)(k|kb|m|mb|g|gb)$", arg, re.IGNORECASE)
    if m_op:
        op, val, unit = m_op.groups()
        b = _unit_to_bytes(float(val), unit)
        if op in [">", ">="]:
            return b, None
        else:
            return None, b
    return None


def parse_tag_filter(arg: str) -> list[str] | None:
    """
    Phân tích chuỗi filter tag / từ khóa:
    #hanhdong, tag:netflix, tags:kinhdi,hanhdong, kw:avatar, contain:vietsub, key:1080p...
    """
    arg = arg.strip()
    if arg.startswith("#") and len(arg) > 1:
        return [arg]
    prefixes = ("tag:", "tags:", "kw:", "find:", "key:", "contain:", "contains:", "word:", "text:", "msg:")
    if arg.lower().startswith(prefixes):
        val = arg.split(":", 1)[1].strip().strip('"\'“”')
        tags = [t.strip().strip('"\'“”') for t in val.split(",") if t.strip().strip('"\'“”')]
        return tags if tags else None
    return None


def parse_tg_chat_identifier(raw: str):
    """Phân tích chuỗi đầu vào thành chat ID hoặc username hoặc 'me'"""
    raw = raw.strip()
    if raw.lower() in ["me", "saved", "saved_messages"]:
        return "me"

    m_c = re.match(r"^(?:https?://)?(?:t(?:elegram)?\.me)/c/(\d+)(?:/\d+)?/?$", raw, re.IGNORECASE)
    if m_c:
        return int(f"-100{m_c.group(1)}")

    m_user = re.match(r"^(?:https?://)?(?:t(?:elegram)?\.me)/([a-zA-Z0-9_]+)(?:/\d+)?/?$", raw, re.IGNORECASE)
    if m_user:
        uname = m_user.group(1)
        if uname.lower() not in ["joinchat", "c"]:
            return f"@{uname}"

    if raw.startswith("-100") and raw[4:].isdigit():
        return int(raw)
    if raw.startswith("-") and raw[1:].isdigit():
        return int(raw)
    if raw.isdigit():
        return int(raw)

    if raw.startswith("@"):
        return raw

    if re.match(r"^[a-zA-Z0-9_]{4,}$", raw):
        return f"@{raw}"

    return raw


class SyncFilter:
    """Bộ lọc thông minh cho tác vụ đồng bộ/kéo phim từ Channel/Group"""
    def __init__(self):
        self.min_duration: int = 0
        self.max_duration: int = 0
        self.tags: list[str] = []
        self.keywords: list[str] = []
        self.min_size: int = 0
        self.max_size: int = 0

    def is_empty(self) -> bool:
        return (
            self.min_duration == 0 and
            self.max_duration == 0 and
            not self.tags and
            not self.keywords and
            self.min_size == 0 and
            self.max_size == 0
        )

    def matches(self, msg: Message) -> bool:
        dur = get_message_duration(msg)
        size = get_message_file_size(msg)

        if self.min_duration > 0:
            if dur > 0 and dur < self.min_duration:
                return False
            if dur == 0 and self.min_duration >= 900:
                if size > 0 and size < 40 * 1024 * 1024:
                    return False
        if self.max_duration > 0:
            if dur > 0 and dur > self.max_duration:
                return False

        if self.min_size > 0 and size > 0 and size < self.min_size:
            return False
        if self.max_size > 0 and size > 0 and size > self.max_size:
            return False

        if self.tags:
            if not message_matches_tags(msg, self.tags):
                return False

        if self.keywords:
            if not message_matches_keywords(msg, self.keywords):
                return False

        return True

    def get_summary(self) -> str:
        items = []
        if self.min_duration > 0:
            min_m = self.min_duration // 60
            items.append(f"⏱ Thời lượng ≥ <b>{min_m}p</b>")
        if self.max_duration > 0:
            max_m = self.max_duration // 60
            items.append(f"⏱ Thời lượng ≤ <b>{max_m}p</b>")
        if self.min_size > 0:
            items.append(f"📦 Dung lượng ≥ <b>{self.min_size // (1024*1024)}MB</b>")
        if self.max_size > 0:
            items.append(f"📦 Dung lượng ≤ <b>{self.max_size // (1024*1024)}MB</b>")

        all_kw = []
        if self.keywords:
            all_kw.extend(self.keywords)
        if self.tags:
            for t in self.tags:
                if t not in all_kw:
                    all_kw.append(t)
        if all_kw:
            kw_str = ", ".join(f"<code>{k}</code>" for k in all_kw)
            items.append(f"🔍 Từ khóa: {kw_str}")

        return " | ".join(items) if items else "Không lọc (Lấy tất cả)"
