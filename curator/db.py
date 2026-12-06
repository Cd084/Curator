"""Curator's own state: jobs, review queue, quarantine, built books, events.

The music catalogue itself lives in the beets database; this one only holds
what Curator needs to remember between runs."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .config import cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT, lane TEXT, title TEXT, params TEXT,
  status TEXT DEFAULT 'queued', progress REAL DEFAULT 0, message TEXT DEFAULT '',
  result TEXT, created REAL, started REAL, finished REAL, cancel INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY, kind TEXT, drop_path TEXT, title TEXT, reason TEXT,
  data TEXT, status TEXT DEFAULT 'pending', created REAL, updated REAL);
CREATE INDEX IF NOT EXISTS reviews_status ON reviews(status, kind);
CREATE TABLE IF NOT EXISTS drops (
  path TEXT PRIMARY KEY, kind TEXT, sig TEXT, status TEXT, note TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS quarantine (
  id INTEGER PRIMARY KEY, kind TEXT, original_path TEXT, quarantine_path TEXT,
  reason TEXT, winner_path TEXT, meta TEXT, created REAL, status TEXT DEFAULT 'held');
CREATE INDEX IF NOT EXISTS quarantine_status ON quarantine(status);
CREATE TABLE IF NOT EXISTS dupes (
  id INTEGER PRIMARY KEY, album TEXT, artist TEXT, key TEXT, data TEXT,
  status TEXT DEFAULT 'open', created REAL);
CREATE TABLE IF NOT EXISTS splits (
  id INTEGER PRIMARY KEY, album_id TEXT, album TEXT, artist TEXT, folders TEXT,
  status TEXT DEFAULT 'open', created REAL);
CREATE TABLE IF NOT EXISTS books (
  id INTEGER PRIMARY KEY, asin TEXT, title TEXT, author TEXT, author_asin TEXT,
  narrator TEXT, series TEXT, path TEXT, source_path TEXT, bitrate INTEGER,
  duration REAL, plex_done INTEGER DEFAULT 0, created REAL);
CREATE INDEX IF NOT EXISTS books_asin ON books(asin);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts REAL, level TEXT, area TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""

_local = threading.local()
_lock = threading.RLock()


def _path() -> str:
    os.makedirs(cfg.data_dir, exist_ok=True)
    return os.path.join(cfg.data_dir, "curator.db")


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(_path(), timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        _local.conn = c
    return c


def init() -> None:
    conn().executescript(SCHEMA)
    cols = {r["name"] for r in conn().execute("PRAGMA table_info(jobs)")}
    if "beat" not in cols:
        conn().execute("ALTER TABLE jobs ADD COLUMN beat REAL")
    if "priority" not in cols:
        conn().execute("ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 0")
    if "genres" not in {r["name"] for r in conn().execute("PRAGMA table_info(books)")}:
        conn().execute("ALTER TABLE books ADD COLUMN genres TEXT")  # JSON list; NULL = not fetched yet
    # Review actions queued before priorities existed: move them to the front,
    # and searches to the quick lane.
    conn().execute("UPDATE jobs SET priority=10 WHERE status='queued' AND COALESCE(priority,0)=0 AND "
                   "kind IN ('music_review','music_tracks','book_one','book_research','music_lookup','music_search') "
                   "AND params LIKE '%review_id%'")
    conn().execute("UPDATE jobs SET lane='quick' WHERE status='queued' AND kind='book_research'")


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    c = conn()
    with _lock:
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise


def q(sql: str, *args: Any) -> list[sqlite3.Row]:
    return conn().execute(sql, args).fetchall()


def one(sql: str, *args: Any) -> sqlite3.Row | None:
    return conn().execute(sql, args).fetchone()


def run(sql: str, *args: Any) -> int:
    with _lock:
        cur = conn().execute(sql, args)
        return cur.lastrowid or cur.rowcount


def jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def jload(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    return json.loads(s)


# --- kv -------------------------------------------------------------------

def get(key: str, default: Any = None) -> Any:
    r = one("SELECT value FROM kv WHERE key=?", key)
    return jload(r["value"], default) if r else default


def put(key: str, value: Any) -> None:
    run("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        key, jdump(value))


# --- events -----------------------------------------------------------------

def event(area: str, message: str, level: str = "info") -> None:
    run("INSERT INTO events(ts,level,area,message) VALUES(?,?,?,?)", time.time(), level, area, message)
    run("DELETE FROM events WHERE id < (SELECT MAX(id) - 5000 FROM events)")
