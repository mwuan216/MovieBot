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
    init_movie_vault_cache()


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


def get_concurrency_limit() -> int:
    """Lấy số lượng job tải đồng thời: 1 (tuần tự lần lượt) hoặc 2 (song song)"""
    val = get_setting("concurrency_limit", "1")
    try:
        lim = int(val)
        return max(1, min(lim, 4))
    except Exception:
        return 1


def set_concurrency_limit(limit: int):
    """Cài đặt số lượng job tải đồng thời"""
    lim = max(1, min(int(limit), 4))
    set_setting("concurrency_limit", str(lim))


def toggle_concurrency_mode() -> int:
    """Chuyển đổi nhanh giữa chế độ Tải tuần tự (1 job) và Song song (2 job)"""
    curr = get_concurrency_limit()
    new_val = 2 if curr == 1 else 1
    set_concurrency_limit(new_val)
    return new_val


def get_crawler_source() -> str:
    """Lấy nguồn phim hiện tại: 'phimapi' (KKPhim), 'vsmov', hoặc 'nguonc'"""
    src = get_setting("crawler_source", "phimapi").lower().strip()
    if src not in ("phimapi", "vsmov", "nguonc"):
        return "phimapi"
    return src


def set_crawler_source(source: str):
    """Cài đặt nguồn phim đang chọn"""
    src = source.lower().strip()
    if src in ("phimapi", "vsmov", "nguonc"):
        set_setting("crawler_source", src)


# ==========================================================
# MOVIE VAULT CACHE CHO APP ANDROID STREAMING
# ==========================================================

def init_movie_vault_cache():
    """Khởi tạo bảng lưu đệm phim cho App Android duyệt kho phim nhanh"""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS movie_vault_cache (
                message_id INTEGER PRIMARY KEY,
                chat_id TEXT NOT NULL,
                title TEXT,
                file_name TEXT,
                caption TEXT,
                file_size INTEGER DEFAULT 0,
                duration INTEGER DEFAULT 0,
                width INTEGER DEFAULT 0,
                height INTEGER DEFAULT 0,
                tags TEXT DEFAULT '',
                has_thumb INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mvc_created ON movie_vault_cache(created_at DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mvc_size ON movie_vault_cache(file_size DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mvc_duration ON movie_vault_cache(duration DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mvc_title ON movie_vault_cache(title);")
        conn.commit()


def upsert_cached_movie(message_id: int, chat_id: str, title: str, file_name: str,
                        caption: str, file_size: int, duration: int, width: int,
                        height: int, tags: str = '', has_thumb: int = 0, created_at: str = None):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO movie_vault_cache
            (message_id, chat_id, title, file_name, caption, file_size, duration, width, height, tags, has_thumb, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now', 'localtime')))
            ON CONFLICT(message_id) DO UPDATE SET
                chat_id=excluded.chat_id,
                title=excluded.title,
                file_name=excluded.file_name,
                caption=excluded.caption,
                file_size=excluded.file_size,
                duration=excluded.duration,
                width=excluded.width,
                height=excluded.height,
                tags=excluded.tags,
                has_thumb=excluded.has_thumb,
                created_at=COALESCE(excluded.created_at, movie_vault_cache.created_at)
        """, (message_id, str(chat_id), title, file_name, caption, file_size, duration, width, height, tags, has_thumb, created_at))
        conn.commit()


def query_cached_movies(page: int = 1, limit: int = 30, search: str = None,
                        sort_by: str = 'upload_desc', tag: str = None) -> dict:
    offset = max(0, (page - 1) * limit)
    conditions = []
    params = []

    if search and search.strip():
        s = f"%{search.strip().lower()}%"
        conditions.append("(LOWER(title) LIKE ? OR LOWER(file_name) LIKE ? OR LOWER(caption) LIKE ? OR LOWER(tags) LIKE ?)")
        params.extend([s, s, s, s])

    if tag and tag.strip():
        t = f"%{tag.strip().lower()}%"
        conditions.append("(LOWER(tags) LIKE ? OR LOWER(caption) LIKE ?)")
        params.extend([t, t])

    where_str = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    # Sort
    order_clause = "ORDER BY created_at DESC, message_id DESC"
    if sort_by == 'upload_asc':
        order_clause = "ORDER BY created_at ASC, message_id ASC"
    elif sort_by == 'size_desc':
        order_clause = "ORDER BY file_size DESC, message_id DESC"
    elif sort_by == 'size_asc':
        order_clause = "ORDER BY file_size ASC, message_id ASC"
    elif sort_by == 'duration_desc':
        order_clause = "ORDER BY duration DESC, message_id DESC"
    elif sort_by == 'duration_asc':
        order_clause = "ORDER BY duration ASC, message_id ASC"
    elif sort_by == 'name_asc':
        order_clause = "ORDER BY title ASC, message_id ASC"
    elif sort_by == 'name_desc':
        order_clause = "ORDER BY title DESC, message_id DESC"

    with get_connection() as conn:
        cursor = conn.cursor()
        count_q = f"SELECT COUNT(*) FROM movie_vault_cache {where_str}"
        cursor.execute(count_q, params)
        total = cursor.fetchone()[0]

        data_q = f"""
            SELECT message_id, chat_id, title, file_name, caption, file_size, duration,
                   width, height, tags, has_thumb, created_at
            FROM movie_vault_cache
            {where_str}
            {order_clause}
            LIMIT ? OFFSET ?
        """
        cursor.execute(data_q, params + [limit, offset])
        rows = cursor.fetchall()

        items = []
        for r in rows:
            tag_list = [x.strip() for x in (r[9] or '').split(',') if x.strip()]
            items.append({
                "id": r[0],
                "message_id": r[0],
                "chat_id": r[1],
                "title": r[2] or r[3] or f"Movie #{r[0]}",
                "file_name": r[3] or f"movie_{r[0]}.mp4",
                "caption": r[4] or '',
                "file_size": r[5] or 0,
                "duration": r[6] or 0,
                "width": r[7] or 0,
                "height": r[8] or 0,
                "tags": tag_list,
                "has_thumb": bool(r[10]),
                "created_at": r[11],
            })

        return {
            "page": page,
            "limit": limit,
            "total": total,
            "pages": (total + limit - 1) // limit if limit > 0 else 1,
            "items": items
        }


def get_cached_movie(message_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT message_id, chat_id, title, file_name, caption, file_size, duration,
                   width, height, tags, has_thumb, created_at
            FROM movie_vault_cache
            WHERE message_id = ?
        """, (message_id,))
        r = cursor.fetchone()
        if not r:
            return None
        return {
            "id": r[0],
            "message_id": r[0],
            "chat_id": r[1],
            "title": r[2] or r[3] or f"Movie #{r[0]}",
            "file_name": r[3] or f"movie_{r[0]}.mp4",
            "caption": r[4] or '',
            "file_size": r[5] or 0,
            "duration": r[6] or 0,
            "width": r[7] or 0,
            "height": r[8] or 0,
            "tags": [x.strip() for x in (r[9] or '').split(',') if x.strip()],
            "has_thumb": bool(r[10]),
            "created_at": r[11],
        }


def get_cached_movies_stats():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM movie_vault_cache")
        total_count, total_bytes = cursor.fetchone()
        return {
            "total_movies": total_count,
            "total_bytes": total_bytes
        }





