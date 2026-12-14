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
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS downloaded_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT UNIQUE NOT NULL,
                title TEXT,
                source TEXT,
                slug TEXT,
                server_name TEXT,
                ep_name TEXT,
                ep_slug TEXT,
                stream_url TEXT,
                stream_hash TEXT,
                file_size_bytes INTEGER DEFAULT 0,
                target_dest TEXT,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dl_item_id ON downloaded_items(item_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dl_stream_hash ON downloaded_items(stream_hash);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dl_slug ON downloaded_items(slug);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dl_title ON downloaded_items(title);")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS persistent_jobs (
                job_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                status_msg_id INTEGER,
                state TEXT NOT NULL,
                file_prefix TEXT NOT NULL,
                file_paths_json TEXT,
                payload_json TEXT NOT NULL,
                created_at REAL
            )
        """)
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
    """Lấy nguồn phim hiện tại: 'phimapi' (KKPhim) hoặc 'vsmov'"""
    src = get_setting("crawler_source", "phimapi").lower().strip()
    if src not in ("phimapi", "vsmov"):
        return "phimapi"
    return src


def set_crawler_source(source: str):
    """Cài đặt nguồn phim đang chọn ('phimapi' hoặc 'vsmov')"""
    src = source.lower().strip()
    if src in ("phimapi", "vsmov"):
        set_setting("crawler_source", src)


def get_uploader_engine() -> str:
    """Lấy công cụ upload hiện tại: 'bot' (BotFather MTProto) hoặc 'user' (Userbot cá nhân)"""
    eng = get_setting("uploader_engine", "bot").lower().strip()
    return "user" if eng == "user" else "bot"


def set_uploader_engine(engine: str):
    """Cài đặt công cụ upload: 'bot' hoặc 'user'"""
    eng = engine.lower().strip()
    if eng not in ("bot", "user"):
        eng = "bot"
    set_setting("uploader_engine", eng)


def toggle_uploader_engine() -> str:
    """Chuyển đổi qua lại giữa 'bot' và 'user'"""
    curr = get_uploader_engine()
    new_val = "user" if curr == "bot" else "bot"
    set_uploader_engine(new_val)
    return new_val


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

        cursor.execute("PRAGMA table_info(movie_vault_cache)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        if "topic_id" not in existing_cols:
            cursor.execute("ALTER TABLE movie_vault_cache ADD COLUMN topic_id INTEGER DEFAULT 0")
        if "topic_name" not in existing_cols:
            cursor.execute("ALTER TABLE movie_vault_cache ADD COLUMN topic_name TEXT DEFAULT ''")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mvc_topic ON movie_vault_cache(topic_id);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS vault_topics (
                topic_id INTEGER PRIMARY KEY,
                chat_id TEXT NOT NULL,
                title TEXT NOT NULL,
                icon_color INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def upsert_vault_topics(chat_id: str, topics: list):
    """Lưu danh sách các forum topic của nhóm gốc"""
    with get_connection() as conn:
        cursor = conn.cursor()
        for t in topics:
            tid = int(t.get("topic_id") or 0)
            if tid <= 0:
                continue
            cursor.execute("""
                INSERT INTO vault_topics (topic_id, chat_id, title, icon_color, updated_at)
                VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
                ON CONFLICT(topic_id) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    title=excluded.title,
                    icon_color=excluded.icon_color,
                    updated_at=datetime('now', 'localtime')
            """, (tid, str(chat_id), t.get("title") or f"Topic #{tid}", int(t.get("icon_color") or 0)))
        conn.commit()


def get_vault_topics() -> list:
    """Lấy danh sách topic kèm số lượng video đã cache trong mỗi topic"""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT t.topic_id, t.chat_id, t.title, t.icon_color,
                   COUNT(m.message_id) AS movie_count
            FROM vault_topics t
            LEFT JOIN movie_vault_cache m ON m.topic_id = t.topic_id
            GROUP BY t.topic_id
            ORDER BY movie_count DESC, t.topic_id ASC
        """)
        rows = cursor.fetchall()
        return [
            {
                "topic_id": r[0],
                "chat_id": r[1],
                "title": r[2],
                "icon_color": r[3] or 0,
                "movie_count": r[4] or 0,
            }
            for r in rows
        ]


def upsert_cached_movie(message_id: int, chat_id: str, title: str, file_name: str,
                        caption: str, file_size: int, duration: int, width: int,
                        height: int, tags: str = '', has_thumb: int = 0, created_at: str = None,
                        topic_id: int = 0, topic_name: str = ''):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO movie_vault_cache
            (message_id, chat_id, title, file_name, caption, file_size, duration, width, height, tags, has_thumb, created_at, topic_id, topic_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now', 'localtime')), ?, ?)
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
                created_at=COALESCE(excluded.created_at, movie_vault_cache.created_at),
                topic_id=CASE WHEN excluded.topic_id > 0 THEN excluded.topic_id ELSE movie_vault_cache.topic_id END,
                topic_name=CASE WHEN excluded.topic_name != '' THEN excluded.topic_name ELSE movie_vault_cache.topic_name END
        """, (message_id, str(chat_id), title, file_name, caption, file_size, duration, width, height, tags, has_thumb, created_at, int(topic_id or 0), topic_name or ''))
        conn.commit()


def query_cached_movies(page: int = 1, limit: int = 30, search: str = None,
                        sort_by: str = 'upload_desc', tag: str = None, topic_id: int = None) -> dict:
    offset = max(0, (page - 1) * limit)
    conditions = []
    params = []

    if topic_id is not None and int(topic_id) > 0:
        conditions.append("topic_id = ?")
        params.append(int(topic_id))

    if search and search.strip():
        s = f"%{search.strip().lower()}%"
        conditions.append("(LOWER(title) LIKE ? OR LOWER(file_name) LIKE ? OR LOWER(caption) LIKE ? OR LOWER(tags) LIKE ? OR LOWER(COALESCE(topic_name, '')) LIKE ?)")
        params.extend([s, s, s, s, s])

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
    elif sort_by in ('name_asc', 'title_asc'):
        order_clause = "ORDER BY title ASC, message_id ASC"
    elif sort_by in ('name_desc', 'title_desc'):
        order_clause = "ORDER BY title DESC, message_id DESC"

    with get_connection() as conn:
        cursor = conn.cursor()
        count_q = f"SELECT COUNT(*) FROM movie_vault_cache {where_str}"
        cursor.execute(count_q, params)
        total = cursor.fetchone()[0]

        data_q = f"""
            SELECT message_id, chat_id, title, file_name, caption, file_size, duration,
                   width, height, tags, has_thumb, created_at, COALESCE(topic_id, 0), COALESCE(topic_name, '')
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
                "topic_id": r[12] or 0,
                "topic_name": r[13] or '',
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


# ==========================================================
# QUẢN LÝ TẬP PHIM ĐÃ TẢI & CHỐNG TẢI TRÙNG LẶP (DEDUPLICATION)
# ==========================================================

def compute_stream_hash(stream_url: str) -> str:
    """Tạo hash rút gọn cho URL stream để định danh và chống tải trùng lặp"""
    if not stream_url:
        return ""
    import hashlib
    clean = stream_url.split("?")[0].strip()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]


def compute_item_id(source: str = "", slug: str = "", server_name: str = "", ep_name: str = "") -> str:
    """Tạo ID duy nhất chuẩn hóa: ví dụ 'phimapi:lan-huong-nhu-co:vietsub:tap-01'"""
    def _norm(s: str) -> str:
        if not s:
            return ""
        import unicodedata, re
        nfkd = unicodedata.normalize('NFKD', str(s).strip().lower())
        res = ''.join([c for c in nfkd if not unicodedata.combining(c)])
        res = res.replace('đ', 'd').replace('Đ', 'D')
        return re.sub(r'[^a-z0-9]+', '-', res).strip('-')

    parts = [_norm(source), _norm(slug), _norm(server_name), _norm(ep_name)]
    return ":".join(p for p in parts if p)


def record_downloaded_item(item_id: str, title: str, source: str = "", slug: str = "",
                           server_name: str = "", ep_name: str = "", ep_slug: str = "",
                           stream_url: str = "", stream_hash: str = "",
                           file_size_bytes: int = 0, target_dest: str = ""):
    """Lưu vết tập phim đã tải hoàn tất vào database"""
    if not item_id:
        item_id = compute_item_id(source, slug, server_name, ep_name or ep_slug)
    if not stream_hash and stream_url:
        stream_hash = compute_stream_hash(stream_url)

    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO downloaded_items (item_id, title, source, slug, server_name, ep_name, ep_slug, stream_url, stream_hash, file_size_bytes, target_dest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                title=excluded.title,
                stream_url=COALESCE(excluded.stream_url, downloaded_items.stream_url),
                stream_hash=COALESCE(excluded.stream_hash, downloaded_items.stream_hash),
                file_size_bytes=excluded.file_size_bytes,
                downloaded_at=CURRENT_TIMESTAMP
        """, (item_id, title, source, slug, server_name, ep_name, ep_slug, stream_url, stream_hash, file_size_bytes, target_dest))
        conn.commit()


def is_item_downloaded(item_id: str = None, stream_hash: str = None, stream_url: str = None,
                       slug: str = None, ep_name: str = None, title: str = None) -> bool:
    """Kiểm tra xem tập phim/video này đã từng tải thành công chưa"""
    with get_connection() as conn:
        cursor = conn.cursor()
        if item_id:
            cursor.execute("SELECT 1 FROM downloaded_items WHERE item_id = ? LIMIT 1", (item_id,))
            if cursor.fetchone():
                return True

        if stream_hash:
            cursor.execute("SELECT 1 FROM downloaded_items WHERE stream_hash = ? LIMIT 1", (stream_hash,))
            if cursor.fetchone():
                return True

        if stream_url:
            sh = compute_stream_hash(stream_url)
            cursor.execute("SELECT 1 FROM downloaded_items WHERE stream_hash = ? LIMIT 1", (sh,))
            if cursor.fetchone():
                return True

        if slug and ep_name:
            import re
            ep_digits = re.findall(r'\d+', ep_name)
            if ep_digits:
                target_num = int(ep_digits[-1])
                cursor.execute("SELECT ep_name, ep_slug FROM downloaded_items WHERE slug = ?", (slug,))
                for row_ep, row_slug in cursor.fetchall():
                    row_digits = re.findall(r'\d+', (row_ep or '') + ' ' + (row_slug or ''))
                    if row_digits and int(row_digits[-1]) == target_num:
                        return True

        if title:
            cursor.execute("SELECT 1 FROM downloaded_items WHERE title = ? LIMIT 1", (title,))
            if cursor.fetchone():
                return True
            cursor.execute("SELECT 1 FROM download_history WHERE title = ? LIMIT 1", (title,))
            if cursor.fetchone():
                return True

    return False


def get_downloaded_ep_indices_for_movie(slug: str = "", title_prefix: str = "") -> set:
    """Trả về tập hợp các số thứ tự tập (int) đã tải xong của bộ phim này (ví dụ {1, 2, ... 16})"""
    downloaded_nums = set()
    import re
    with get_connection() as conn:
        cursor = conn.cursor()
        if slug:
            cursor.execute("SELECT ep_name, ep_slug, title FROM downloaded_items WHERE slug = ?", (slug,))
            for ep_name, ep_slug, title in cursor.fetchall():
                comb = f"{ep_name or ''} {ep_slug or ''} {title or ''}"
                digits = re.findall(r'(?:t[aậ]p|ep|part)?\s*(\d+)', comb, re.IGNORECASE)
                for d in digits:
                    try:
                        downloaded_nums.add(int(d))
                    except ValueError:
                        pass

        if title_prefix:
            prefix_pattern = f"%{title_prefix.strip()}%"
            cursor.execute("SELECT title FROM download_history WHERE title LIKE ?", (prefix_pattern,))
            for (t,) in cursor.fetchall():
                digits = re.findall(r'(?:t[aậ]p|ep|part)?\s*(\d+)', t or '', re.IGNORECASE)
                for d in digits:
                    try:
                        downloaded_nums.add(int(d))
                    except ValueError:
                        pass

    return downloaded_nums


def get_downloaded_items_count() -> int:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM downloaded_items")
        return cursor.fetchone()[0]


# ==========================================================
# PERSISTENT JOB QUEUE (AUTO-RESUME KHI RESTART BOT)
# ==========================================================

def save_persistent_job(job_id: int, chat_id: int, status_msg_id: int, state: str,
                        file_prefix: str, file_paths: list, payload: dict, created_at: float):
    import json
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO persistent_jobs (
                job_id, chat_id, status_msg_id, state, file_prefix, file_paths_json, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            job_id,
            chat_id,
            status_msg_id,
            state,
            file_prefix,
            json.dumps(file_paths or [], ensure_ascii=False),
            json.dumps(payload or {}, ensure_ascii=False),
            created_at
        ))


def update_persistent_job_state(job_id: int, state: str, file_paths: list = None, status_msg_id: int = None):
    import json
    with get_connection() as conn:
        cursor = conn.cursor()
        if file_paths is not None and status_msg_id is not None:
            cursor.execute(
                "UPDATE persistent_jobs SET state = ?, file_paths_json = ?, status_msg_id = ? WHERE job_id = ?",
                (state, json.dumps(file_paths, ensure_ascii=False), status_msg_id, job_id)
            )
        elif file_paths is not None:
            cursor.execute(
                "UPDATE persistent_jobs SET state = ?, file_paths_json = ? WHERE job_id = ?",
                (state, json.dumps(file_paths, ensure_ascii=False), job_id)
            )
        elif status_msg_id is not None:
            cursor.execute(
                "UPDATE persistent_jobs SET state = ?, status_msg_id = ? WHERE job_id = ?",
                (state, status_msg_id, job_id)
            )
        else:
            cursor.execute(
                "UPDATE persistent_jobs SET state = ? WHERE job_id = ?",
                (state, job_id)
            )


def remove_persistent_job(job_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM persistent_jobs WHERE job_id = ?", (job_id,))


def get_all_persistent_jobs() -> list:
    import json
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT job_id, chat_id, status_msg_id, state, file_prefix, file_paths_json, payload_json, created_at
            FROM persistent_jobs
            ORDER BY created_at ASC, job_id ASC
        """)
        rows = cursor.fetchall()
        result = []
        for r in rows:
            try:
                fps = json.loads(r[5]) if r[5] else []
            except Exception:
                fps = []
            try:
                pl = json.loads(r[6]) if r[6] else {}
            except Exception:
                pl = {}
            result.append({
                "job_id": r[0],
                "chat_id": r[1],
                "status_msg_id": r[2],
                "state": r[3],
                "file_prefix": r[4],
                "file_paths": fps,
                "payload": pl,
                "created_at": r[7] or 0.0
            })
        return result



# ==========================================================
# SYNCED VIDEOS HISTORY (CHỐNG FORWARD TRÙNG LẶP KHI /SYNC)
# ==========================================================

def init_synced_videos_table():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS synced_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dest_key TEXT NOT NULL,
                source_chat_id INTEGER NOT NULL,
                source_msg_id INTEGER NOT NULL,
                file_unique_id TEXT,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(dest_key, source_chat_id, source_msg_id)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_synced_dest_msg ON synced_videos(dest_key, source_chat_id, source_msg_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_synced_dest_fuid ON synced_videos(dest_key, file_unique_id);")
        conn.commit()


try:
    init_synced_videos_table()
except Exception:
    pass


def record_synced_video(dest_key: str, source_chat_id: int, source_msg_id: int, file_unique_id: str = None):
    """Ghi nhận video đã được forward/reup thành công về đích dest_key để không bao giờ gửi trùng lại"""
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO synced_videos (dest_key, source_chat_id, source_msg_id, file_unique_id)
                VALUES (?, ?, ?, ?)
            """, (str(dest_key), int(source_chat_id), int(source_msg_id), str(file_unique_id or "")))
            conn.commit()
    except Exception:
        pass


def get_synced_video_keys(dest_key: str) -> tuple[set, set]:
    """
    Lấy tập hợp các video đã từng được đồng bộ về dest_key.
    Trả về: (synced_msg_pairs, synced_file_uids)
      - synced_msg_pairs: set of (source_chat_id, source_msg_id)
      - synced_file_uids: set of file_unique_id
    """
    msg_pairs = set()
    file_uids = set()
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT source_chat_id, source_msg_id, file_unique_id
                FROM synced_videos
                WHERE dest_key = ?
            """, (str(dest_key),))
            for s_cid, s_mid, f_uid in cursor.fetchall():
                msg_pairs.add((int(s_cid), int(s_mid)))
                if f_uid:
                    file_uids.add(str(f_uid))
    except Exception:
        pass
    return msg_pairs, file_uids

# ==========================================================
# WEB WATCHLIST (THEO DÕI) & WATCH HISTORY (LỊCH SỬ XEM)
# ==========================================================

def init_web_user_tables():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS web_watchlist (
                item_key TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                slug TEXT DEFAULT '',
                message_id INTEGER DEFAULT 0,
                title TEXT NOT NULL,
                origin_name TEXT DEFAULT '',
                poster_url TEXT DEFAULT '',
                year TEXT DEFAULT '',
                quality TEXT DEFAULT '',
                episode_current TEXT DEFAULT '',
                added_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS web_watch_history (
                item_key TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                slug TEXT DEFAULT '',
                message_id INTEGER DEFAULT 0,
                title TEXT NOT NULL,
                origin_name TEXT DEFAULT '',
                poster_url TEXT DEFAULT '',
                episode_name TEXT DEFAULT '',
                stream_url TEXT DEFAULT '',
                watched_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def get_watchlist(limit: int = 100) -> list:
    init_web_user_tables()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT item_key, source_type, slug, message_id, title, origin_name,
                   poster_url, year, quality, episode_current, added_at
            FROM web_watchlist
            ORDER BY added_at DESC
            LIMIT ?
        """, (limit,))
        return [
            {
                "item_key": r[0],
                "source_type": r[1],
                "slug": r[2],
                "message_id": r[3],
                "title": r[4],
                "origin_name": r[5],
                "poster_url": r[6],
                "year": r[7],
                "quality": r[8],
                "episode_current": r[9],
                "added_at": r[10],
            }
            for r in cursor.fetchall()
        ]


def toggle_watchlist(item: dict) -> bool:
    init_web_user_tables()
    key = item.get("item_key") or (f"kk:{item.get('slug')}" if item.get("slug") else f"tg:{item.get('message_id')}")
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM web_watchlist WHERE item_key = ?", (key,))
        exists = cursor.fetchone() is not None
        if exists:
            cursor.execute("DELETE FROM web_watchlist WHERE item_key = ?", (key,))
            conn.commit()
            return False
        cursor.execute("""
            INSERT INTO web_watchlist
            (item_key, source_type, slug, message_id, title, origin_name, poster_url, year, quality, episode_current, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
        """, (
            key,
            item.get("source_type", "kkphim"),
            item.get("slug", ""),
            int(item.get("message_id") or 0),
            item.get("title", "Phim"),
            item.get("origin_name", ""),
            item.get("poster_url", ""),
            str(item.get("year") or ""),
            item.get("quality", ""),
            item.get("episode_current", ""),
        ))
        conn.commit()
        return True


def get_watch_history(limit: int = 100) -> list:
    init_web_user_tables()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT item_key, source_type, slug, message_id, title, origin_name,
                   poster_url, episode_name, stream_url, watched_at
            FROM web_watch_history
            ORDER BY watched_at DESC
            LIMIT ?
        """, (limit,))
        return [
            {
                "item_key": r[0],
                "source_type": r[1],
                "slug": r[2],
                "message_id": r[3],
                "title": r[4],
                "origin_name": r[5],
                "poster_url": r[6],
                "episode_name": r[7],
                "stream_url": r[8],
                "watched_at": r[9],
            }
            for r in cursor.fetchall()
        ]


def add_watch_history(item: dict):
    init_web_user_tables()
    key = item.get("item_key") or (f"kk:{item.get('slug')}" if item.get("slug") else f"tg:{item.get('message_id')}")
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO web_watch_history
            (item_key, source_type, slug, message_id, title, origin_name, poster_url, episode_name, stream_url, watched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
            ON CONFLICT(item_key) DO UPDATE SET
                title=excluded.title,
                origin_name=excluded.origin_name,
                poster_url=CASE WHEN excluded.poster_url != '' THEN excluded.poster_url ELSE web_watch_history.poster_url END,
                episode_name=excluded.episode_name,
                stream_url=excluded.stream_url,
                watched_at=datetime('now', 'localtime')
        """, (
            key,
            item.get("source_type", "kkphim"),
            item.get("slug", ""),
            int(item.get("message_id") or 0),
            item.get("title", "Phim"),
            item.get("origin_name", ""),
            item.get("poster_url", ""),
            item.get("episode_name", ""),
            item.get("stream_url", ""),
        ))
        conn.commit()


def clear_watch_history():
    init_web_user_tables()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM web_watch_history")
        conn.commit()
