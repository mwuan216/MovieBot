import sqlite3
import os
from urllib.parse import urlparse

DB_FILE = "user_vault.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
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
    conn.commit()
    conn.close()

def add_source(user_id: int, alias: str, referer_url: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO sources (user_id, alias, referer_url, is_active)
        VALUES (?, ?, ?, 0)
        ON CONFLICT(user_id, alias) DO UPDATE SET referer_url=excluded.referer_url
    """, (user_id, alias.lower(), referer_url))
    conn.commit()
    conn.close()

def get_user_referer(user_id: int, stream_url: str) -> str:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT referer_url FROM sources WHERE user_id = ? AND is_active = 1 LIMIT 1", (user_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return row[0]
    
    parsed = urlparse(stream_url)
    return f"{parsed.scheme}://{parsed.netloc}/"