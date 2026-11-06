import sys
import os
import time
from datetime import datetime
from collections import deque
import threading

LOG_BUFFER = deque(maxlen=500)
LOG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot_runtime.log")
LOG_LOCK = threading.Lock()
LAST_FLUSH_TIME = 0.0

def _flush_buffer_to_disk_locked():
    """Ghi đè nội dung 500 dòng log gần nhất vào file bot_runtime.log"""
    try:
        content = "\n".join(list(LOG_BUFFER))
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write(content + "\n")
    except Exception:
        pass

class RingBufferLogger:
    def __init__(self, original_stream):
        self.original_stream = original_stream

    def write(self, data):
        global LAST_FLUSH_TIME
        if not data:
            return
        try:
            self.original_stream.write(data)
            self.original_stream.flush()
        except Exception:
            pass

        if data.strip():
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with LOG_LOCK:
                for line in data.splitlines():
                    clean_line = line.strip()
                    if clean_line:
                        formatted = f"[{ts}] {clean_line}"
                        LOG_BUFFER.append(formatted)
                
                now = time.time()
                if now - LAST_FLUSH_TIME >= 1.0 or len(LOG_BUFFER) < 5:
                    LAST_FLUSH_TIME = now
                    _flush_buffer_to_disk_locked()

    def flush(self):
        try:
            self.original_stream.flush()
        except Exception:
            pass
        with LOG_LOCK:
            _flush_buffer_to_disk_locked()

    def isatty(self):
        return getattr(self.original_stream, "isatty", lambda: False)()


def get_recent_logs(lines: int = 100) -> str:
    """Lấy N dòng log gần nhất từ Ring Buffer"""
    with LOG_LOCK:
        selected = list(LOG_BUFFER)[-lines:]
    return "\n".join(selected)


def dump_logs_to_file():
    """Ghi 500 dòng log hiện tại vào file bot_runtime.log"""
    try:
        with LOG_LOCK:
            content = "\n".join(list(LOG_BUFFER))
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write(content + "\n")
    except Exception:
        pass


def setup_logging():
    """Thiết lập capture stdout/stderr qua RingBufferLogger và bảo toàn lịch sử log cũ"""
    if sys.platform.startswith("win"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                for line in f.read().splitlines()[-500:]:
                    if line.strip():
                        LOG_BUFFER.append(line.strip())
        except Exception:
            pass
    sys.stdout = RingBufferLogger(sys.stdout)
    sys.stderr = RingBufferLogger(sys.stderr)
