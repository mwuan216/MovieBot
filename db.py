import sqlite3
import os
from urllib.parse import urlparse

DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_vault.db")

def get_connection():
    """Tạo kết nối SQLite có timeout và hỗ trợ truy cập an toàn giữa các luồng"""
    conn = sqlite3.connect(DB_FILE, timeout=15)
    return conn

def init_db():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                alias TEXT NOT NULL,
                referer_url TEXT NOT NULL,
                is_active INTEGER DEFAULT 0,
                UNIQUE(user_id, alias)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS download_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT,
                file_size_bytes INTEGER DEFAULT 0,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        # Indexes tối ưu truy vấn
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sources_user ON sources(user_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_user_date ON download_history(user_id, downloaded_at);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_date ON download_history(downloaded_at);")


def add_source(user_id: int, alias: str, referer_url: str):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO sources (user_id, alias, referer_url, is_active)
            VALUES (?, ?, ?, 0)
            ON CONFLICT(user_id, alias) DO UPDATE SET referer_url=excluded.referer_url
        """, (user_id, alias.strip().lower(), referer_url.strip()))
        conn.commit()

def list_sources(user_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT alias, referer_url, is_active FROM sources
            WHERE user_id = ? ORDER BY id DESC
        """, (user_id,))
        rows = cursor.fetchall()
        return [{"alias": r[0], "referer_url": r[1], "is_active": bool(r[2])} for r in rows]

def delete_source(user_id: int, alias: str) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM sources WHERE user_id = ? AND alias = ?", (user_id, alias.strip().lower()))
        changed = cursor.rowcount > 0
        conn.commit()
        return changed

def set_active_source(user_id: int, alias: str) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE sources SET is_active = 0 WHERE user_id = ?", (user_id,))
        cursor.execute("UPDATE sources SET is_active = 1 WHERE user_id = ? AND alias = ?", (user_id, alias.strip().lower()))
        changed = cursor.rowcount > 0
        conn.commit()
        return changed

def get_best_referer(user_id: int, stream_url: str) -> str:
    with get_connection() as conn:
        cursor = conn.cursor()

        # 1. Kiểm tra nguồn đang kích hoạt chủ động
        cursor.execute("SELECT referer_url FROM sources WHERE user_id = ? AND is_active = 1 LIMIT 1", (user_id,))
        row = cursor.fetchone()
        if row and row[0]:
            return row[0]

        # 2. Kiểm tra xem domain của stream có khớp với bất kỳ nguồn nào đã lưu không
        cursor.execute("SELECT alias, referer_url FROM sources WHERE user_id = ?", (user_id,))
        all_sources = cursor.fetchall()

    parsed = urlparse(stream_url)
    stream_netloc = parsed.netloc.lower()
    for alias, ref in all_sources:
        ref_netloc = urlparse(ref).netloc.lower()
        if alias in stream_netloc or (ref_netloc and ref_netloc in stream_netloc):
            return ref

    # 3. Mặc định trả về origin/netloc
    return f"{parsed.scheme}://{parsed.netloc}/"

def record_download(user_id: int, title: str, file_size_bytes: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO download_history (user_id, title, file_size_bytes)
            VALUES (?, ?, ?)
        """, (user_id, title, file_size_bytes))
        conn.commit()

def get_download_stats(user_id: int = None) -> dict:
    with get_connection() as conn:
        cursor = conn.cursor()

        # Tổng cộng
        if user_id:
            cursor.execute("SELECT COUNT(*), COALESCE(SUM(file_size_bytes), 0) FROM download_history WHERE user_id = ?", (user_id,))
        else:
            cursor.execute("SELECT COUNT(*), COALESCE(SUM(file_size_bytes), 0) FROM download_history")
        total_count, total_bytes = cursor.fetchone()

        # Hôm nay
        if user_id:
            cursor.execute("""
                SELECT COUNT(*), COALESCE(SUM(file_size_bytes), 0) FROM download_history
                WHERE user_id = ? AND date(downloaded_at, 'localtime') = date('now', 'localtime')
            """, (user_id,))
        else:
            cursor.execute("""
                SELECT COUNT(*), COALESCE(SUM(file_size_bytes), 0) FROM download_history
                WHERE date(downloaded_at, 'localtime') = date('now', 'localtime')
            """)
        today_count, today_bytes = cursor.fetchone()

        return {
            "total_count": total_count,
            "total_bytes": total_bytes,
            "today_count": today_count,
            "today_bytes": today_bytes,
        }


def get_setting(key: str, default: str = None) -> str:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row[0] if row else default


def set_setting(key: str, value: str):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, str(value).strip()))
        conn.commit()


def get_upload_destination() -> str:
    return get_setting("upload_dest", "me")


def set_upload_destination(dest: str):
    set_setting("upload_dest", dest)


def get_topic_destinations() -> dict:
    """Lấy cấu hình group và topic ID cho movie, mp3, photo"""
    return {
        "group_id": get_setting("vault_group_id", None),
        "movie_group_id": get_setting("vault_movie_group_id", None) or get_setting("vault_group_id", None),
        "topic_movie": get_setting("vault_topic_movie", None),
        "topic_mp3": get_setting("vault_topic_mp3", None),
        "topic_photo": get_setting("vault_topic_photo", None),
    }


def set_topic_destinations(group_id: str = None, topic_movie: str = None, topic_mp3: str = None, topic_photo: str = None, movie_group_id: str = None):
    """Cập nhật cấu hình group và các topic"""
    if group_id:
        set_setting("vault_group_id", str(group_id))
    if movie_group_id:
        set_setting("vault_movie_group_id", str(movie_group_id))
    if topic_movie:
        set_setting("vault_topic_movie", str(topic_movie))
    if topic_mp3:
        set_setting("vault_topic_mp3", str(topic_mp3))
    if topic_photo:
        set_setting("vault_topic_photo", str(topic_photo))


def get_download_mode() -> str:
    """Lấy chế độ tải hiện tại: 'movie' (mặc định) hoặc 'mp3'"""
    return get_setting("download_mode", "movie")


def set_download_mode(mode: str):
    """Đặt chế độ tải: 'movie' hoặc 'mp3'"""
    set_setting("download_mode", mode.strip().lower())




