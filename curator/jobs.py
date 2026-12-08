"""A small persistent job queue with one worker per lane.

Music jobs share beets' global state, so they run one at a time in the
"music" lane. Audiobook jobs run in the "books" lane: a pool of worker
threads whose size can be changed while running (set_book_workers)."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from typing import Any, Callable

from . import db
from .config import cfg

log = logging.getLogger("curator.jobs")

HANDLERS: dict[str, tuple[str, Callable[["Ctx", dict], Any]]] = {}
_wake = {"music": threading.Event(), "books": threading.Event(), "quick": threading.Event()}
PRIORITY_USER = 10  # things you clicked on run before background work


class Cancelled(Exception):
    pass


class Ctx:
    def __init__(self, job_id: int):
        self.id = job_id
        self._last = 0.0

    def progress(self, frac: float | None = None, message: str | None = None, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last < 1.0:
            return
        self._last = now
        sets, args = ["beat=?"], [now]
        if frac is not None:
            sets.append("progress=?"); args.append(max(0.0, min(1.0, frac)))
        if message is not None:
            sets.append("message=?"); args.append(message[:500])
        db.run(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", *args, self.id)
        self.check()

    def step(self, message: str, frac: float | None = None) -> None:
        """A new stage of the job: always shown straight away."""
        self.progress(frac, message, force=True)

    def check(self) -> None:
        r = db.one("SELECT cancel FROM jobs WHERE id=?", self.id)
        if r and r["cancel"]:
            raise Cancelled()


def handler(kind: str, lane: str):
    def deco(fn):
        HANDLERS[kind] = (lane, fn)
        return fn
    return deco


def submit(kind: str, title: str, params: dict | None = None, dedupe: bool = True, priority: int = 0) -> int:
    """Queue a job. With dedupe, an identical queued/running job is reused
    (and raised to the given priority)."""
    lane = HANDLERS[kind][0]
    p = db.jdump(params or {})
    if dedupe:
        r = db.one("SELECT id FROM jobs WHERE kind=? AND params=? AND status IN ('queued','running')", kind, p)
        if r:
            if priority:
                db.run("UPDATE jobs SET priority=MAX(COALESCE(priority,0),?) WHERE id=?", priority, r["id"])
            return r["id"]
    jid = db.run("INSERT INTO jobs(kind,lane,title,params,created,priority) VALUES(?,?,?,?,?,?)",
                 kind, lane, title, p, time.time(), priority)
    _wake[lane].set()
    return jid


def cancel(job_id: int) -> None:
    db.run("UPDATE jobs SET cancel=1 WHERE id=? AND status IN ('queued','running')", job_id)
    db.run("UPDATE jobs SET status='cancelled', finished=? WHERE id=? AND status='queued'", time.time(), job_id)


def _claim(lane: str) -> Any:
    with db.tx() as c:
        r = c.execute("SELECT * FROM jobs WHERE lane=? AND status='queued' ORDER BY COALESCE(priority,0) DESC, id LIMIT 1", (lane,)).fetchone()
        if not r:
            return None
        c.execute("UPDATE jobs SET status='running', started=?, beat=?, message='Starting' WHERE id=?",
                  (time.time(), time.time(), r["id"]))
        return r


MAX_BOOK_WORKERS = 16
_book_target = 0
_book_threads: dict[int, threading.Thread] = {}
_pool_lock = threading.Lock()


def book_workers() -> int:
    return _book_target


def set_book_workers(n: int) -> int:
    """Resize the audiobook pool now. New slots start at once; surplus
    ones finish the book they're on, then stop."""
    global _book_target
    n = max(1, min(MAX_BOOK_WORKERS, int(n)))
    with _pool_lock:
        _book_target = n
        for slot in range(n):
            if slot not in _book_threads:
                t = threading.Thread(target=_worker, args=("books", slot), name=f"worker-books-{slot}", daemon=True)
                _book_threads[slot] = t
                t.start()
    _wake["books"].set()
    return n


def _retire(lane: str, slot: int | None) -> bool:
    """True when this books slot is beyond the pool size and should stop."""
    if lane != "books" or slot is None or slot < _book_target:
        return False
    with _pool_lock:
        if slot < _book_target:  # raised again meanwhile
            return False
        _book_threads.pop(slot, None)
        return True


def _worker(lane: str, slot: int | None = None) -> None:
    while True:
        if _retire(lane, slot):
            log.info("books worker %s stopped (pool is now %s)", slot, _book_target)
            return
        job = None
        try:
            job = _claim(lane)
        except Exception:
            log.exception("claim failed")
        if job is None:
            _wake[lane].wait(5)
            _wake[lane].clear()
            continue
        ctx = Ctx(job["id"])
        _, fn = HANDLERS[job["kind"]]
        try:
            result = fn(ctx, db.jload(job["params"], {}))
            db.run("UPDATE jobs SET status='done', progress=1, finished=?, result=?, message=? WHERE id=?",
                   time.time(), db.jdump(result), summarize(result), job["id"])
        except Cancelled:
            db.run("UPDATE jobs SET status='cancelled', finished=? WHERE id=?", time.time(), job["id"])
        except Exception as e:  # keep the worker alive whatever happens
            log.exception("job %s failed", job["id"])
            db.run("UPDATE jobs SET status='failed', finished=?, message=?, result=? WHERE id=?",
                   time.time(), f"{type(e).__name__}: {e}"[:500], db.jdump({"trace": traceback.format_exc()[-4000:]}),
                   job["id"])
            db.event(job["kind"], f"{job['title']} failed: {e}", "error")


def summarize(result) -> str:
    """One line for the Jobs page, e.g. 'applied: 1, review: 0'."""
    if not isinstance(result, dict):
        return ""
    parts = []
    for k, v in result.items():
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, (int, float)) or (isinstance(v, str) and len(v) < 120):
            parts.append(f"{k.replace('_', ' ')}: {v}")
        elif isinstance(v, list):
            parts.append(f"{k.replace('_', ' ')}: {len(v)}")
    return ", ".join(parts)[:300]


def start_workers() -> None:
    # Anything left 'running' was interrupted by a restart.
    db.run("UPDATE jobs SET status='failed', message='interrupted by restart', finished=? WHERE status='running'",
           time.time())
    for i, lane in enumerate(["music", "quick"]):
        threading.Thread(target=_worker, args=(lane,), name=f"worker-{lane}-{i}", daemon=True).start()
    set_book_workers(db.get("book_workers") or cfg.book_workers)  # saved choice wins over BOOK_WORKERS


def prune_history(keep_days: int = 14) -> None:
    db.run("DELETE FROM jobs WHERE status IN ('done','cancelled','failed') AND finished < ?",
           time.time() - keep_days * 86400)
