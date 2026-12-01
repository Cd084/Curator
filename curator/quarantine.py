"""Files Curator removes are moved here instead of being deleted, and purged
after QUARANTINE_DAYS. Anything can be restored to where it came from."""

from __future__ import annotations

import os
import shutil
import time

from . import db
from .config import cfg


def _root(kind: str) -> str:
    return cfg.music_quarantine if kind == "music" else cfg.books_quarantine


def _lib(kind: str) -> str:
    return cfg.music_library if kind == "music" else cfg.books_library


def _relative(kind: str, path: str) -> str:
    for base in (_lib(kind), cfg.music_inbox if kind == "music" else cfg.books_inbox, cfg.books_legacy):
        if base and os.path.abspath(path).startswith(os.path.abspath(base) + os.sep):
            return os.path.relpath(path, base)
    return path.lstrip("/\\").replace(":", "")


def move_any(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError:
        shutil.move(src, dst)


def hold(kind: str, path: str, reason: str, winner: str = "", meta: dict | None = None) -> int:
    """Move a file or folder into quarantine and record it."""
    stamp = time.strftime("%Y-%m-%d")
    dst = os.path.join(_root(kind), stamp, _relative(kind, path))
    base, ext = os.path.splitext(dst)
    n = 1
    while os.path.exists(dst):
        dst = f"{base} ~{n}{ext}"
        n += 1
    move_any(path, dst)
    return db.run("INSERT INTO quarantine(kind,original_path,quarantine_path,reason,winner_path,meta,created) "
                  "VALUES(?,?,?,?,?,?,?)", kind, path, dst, reason, winner, db.jdump(meta or {}), time.time())


def restore(qid: int) -> str:
    r = db.one("SELECT * FROM quarantine WHERE id=? AND status='held'", qid)
    if not r:
        raise ValueError("not in quarantine")
    dst = r["original_path"]
    if os.path.exists(dst):
        base, ext = os.path.splitext(dst)
        dst = f"{base} (restored){ext}"
    move_any(r["quarantine_path"], dst)
    db.run("UPDATE quarantine SET status='restored' WHERE id=?", qid)
    db.event("quarantine", f"Restored {dst}")
    return dst


def purge(qid: int) -> None:
    r = db.one("SELECT * FROM quarantine WHERE id=? AND status='held'", qid)
    if not r:
        return
    p = r["quarantine_path"]
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
    elif os.path.exists(p):
        os.remove(p)
    _prune_empty(os.path.dirname(p), _root(r["kind"]))
    db.run("UPDATE quarantine SET status='purged' WHERE id=?", qid)


def purge_expired() -> int:
    cutoff = time.time() - cfg.quarantine_days * 86400
    rows = db.q("SELECT id FROM quarantine WHERE status='held' AND created < ?", cutoff)
    for r in rows:
        purge(r["id"])
    return len(rows)


def _prune_empty(d: str, stop: str) -> None:
    stop = os.path.abspath(stop)
    d = os.path.abspath(d)
    while d.startswith(stop + os.sep):
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


prune_empty = _prune_empty
