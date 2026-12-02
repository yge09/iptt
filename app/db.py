"""SQLite 数据库管理层（线程安全，支持 WAL 高并发读写）."""

import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from app.config import DB_PATH, DEFAULT_SETTINGS, PRESET_SOURCES

_db_lock = threading.RLock()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    """初始化表结构、索引并写入默认配置与预设开源源."""
    with _db_lock:
        conn = get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'url', -- url | manual
                    content TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 80,
                    note TEXT NOT NULL DEFAULT '',
                    stream_count INTEGER NOT NULL DEFAULT 0,
                    last_sync_at INTEGER NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS streams (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER NOT NULL,
                    raw_name TEXT NOT NULL,
                    raw_group TEXT NOT NULL DEFAULT '',
                    std_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    tvg_id TEXT NOT NULL DEFAULT '',
                    tvg_name TEXT NOT NULL DEFAULT '',
                    logo_url TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    url_hash TEXT NOT NULL,
                    ip_version TEXT NOT NULL DEFAULT 'ipv4', -- ipv4 | ipv6 | domain
                    resolved_ip_version TEXT NOT NULL DEFAULT '', -- ipv4 | ipv6 | dual
                    protocol TEXT NOT NULL DEFAULT 'hls', -- hls | http-ts | flv | rtp | rtsp | other
                    status TEXT NOT NULL DEFAULT 'untested', -- online | offline | loop | untested
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    speed_kbps REAL NOT NULL DEFAULT 0.0,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    resolution TEXT NOT NULL DEFAULT '',
                    codec TEXT NOT NULL DEFAULT '',
                    fps REAL NOT NULL DEFAULT 0.0,
                    probe_method TEXT NOT NULL DEFAULT '',
                    fail_reason TEXT NOT NULL DEFAULT '',
                    fail_streak INTEGER NOT NULL DEFAULT 0,
                    quality_score REAL NOT NULL DEFAULT 0.0,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    disabled INTEGER NOT NULL DEFAULT 0,
                    sort_order INTEGER NOT NULL DEFAULT 9999,
                    last_checked_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(source_id, url_hash),
                    FOREIGN KEY(source_id) REFERENCES sources(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_streams_std_name ON streams(std_name);
                CREATE INDEX IF NOT EXISTS idx_streams_category ON streams(category);
                CREATE INDEX IF NOT EXISTS idx_streams_status ON streams(status);
                CREATE INDEX IF NOT EXISTS idx_streams_score ON streams(quality_score DESC);
                CREATE INDEX IF NOT EXISTS idx_streams_url_hash ON streams(url_hash);

                CREATE TABLE IF NOT EXISTS task_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER NOT NULL DEFAULT 0
                );
                """
            )

            now = int(time.time())
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, str(v), now),
                )

            cur = conn.execute("SELECT COUNT(*) AS cnt FROM sources")
            if cur.fetchone()["cnt"] == 0:
                for src in PRESET_SOURCES:
                    conn.execute(
                        """
                        INSERT INTO sources (name, url, source_type, content, enabled, priority, note, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            src["name"],
                            src["url"],
                            src.get("source_type", "url"),
                            src.get("content", ""),
                            src.get("enabled", 1),
                            src.get("priority", 80),
                            src.get("note", ""),
                            now,
                        ),
                    )
            conn.commit()
        finally:
            conn.close()


def get_settings() -> Dict[str, str]:
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            merged = dict(DEFAULT_SETTINGS)
            for r in rows:
                merged[r["key"]] = r["value"]
            return merged
        finally:
            conn.close()


def update_settings(updates: Dict[str, Any]) -> Dict[str, str]:
    now = int(time.time())
    with _db_lock:
        conn = get_conn()
        try:
            for k, v in updates.items():
                if k in DEFAULT_SETTINGS:
                    conn.execute(
                        """
                        INSERT INTO settings (key, value, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (k, str(v), now),
                    )
            conn.commit()
        finally:
            conn.close()
    return get_settings()


def list_sources() -> List[Dict[str, Any]]:
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(
                """
                SELECT s.*,
                       (SELECT COUNT(*) FROM streams st WHERE st.source_id = s.id AND st.status = 'online') AS online_count
                FROM sources s
                ORDER BY s.priority DESC, s.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def get_source(source_id: int) -> Optional[Dict[str, Any]]:
    with _db_lock:
        conn = get_conn()
        try:
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def save_source(data: Dict[str, Any], source_id: Optional[int] = None) -> int:
    now = int(time.time())
    with _db_lock:
        conn = get_conn()
        try:
            if source_id:
                conn.execute(
                    """
                    UPDATE sources
                    SET name=?, url=?, source_type=?, content=?, enabled=?, priority=?, note=?
                    WHERE id=?
                    """,
                    (
                        data.get("name", "未命名源").strip(),
                        data.get("url", "local://custom").strip() or "local://custom",
                        data.get("source_type", "url"),
                        data.get("content", ""),
                        1 if data.get("enabled", True) else 0,
                        int(data.get("priority", 80)),
                        data.get("note", ""),
                        source_id,
                    ),
                )
                conn.commit()
                return source_id
            else:
                cur = conn.execute(
                    """
                    INSERT INTO sources (name, url, source_type, content, enabled, priority, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        data.get("name", "自定义源").strip(),
                        data.get("url", "local://custom").strip() or "local://custom",
                        data.get("source_type", "url"),
                        data.get("content", ""),
                        1 if data.get("enabled", True) else 0,
                        int(data.get("priority", 80)),
                        data.get("note", ""),
                        now,
                    ),
                )
                conn.commit()
                return int(cur.lastrowid)
        finally:
            conn.close()


def delete_source(source_id: int) -> None:
    with _db_lock:
        conn = get_conn()
        try:
            conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            conn.commit()
        finally:
            conn.close()


def add_task_log(task_type: str, status: str, summary: str, started_at: int, finished_at: int = 0) -> int:
    with _db_lock:
        conn = get_conn()
        try:
            cur = conn.execute(
                """
                INSERT INTO task_logs (task_type, status, summary, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task_type, status, summary, started_at, finished_at or int(time.time())),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def list_task_logs(limit: int = 20) -> List[Dict[str, Any]]:
    with _db_lock:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM task_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
