"""A small persistent job queue with one worker per lane.

Music jobs share beets' global state, so they run one at a time in the
"music" lane. Audiobook jobs run in the "books" lane (BOOK_WORKERS threads)."""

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


def _worker(lane: str) -> None:
    while True:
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
    lanes = ["music", "quick"] + ["books"] * max(1, cfg.book_workers)
    for i, lane in enumerate(lanes):
        threading.Thread(target=_worker, args=(lane,), name=f"worker-{lane}-{i}", daemon=True).start()


def prune_history(keep_days: int = 14) -> None:
    db.run("DELETE FROM jobs WHERE status IN ('done','cancelled','failed') AND finished < ?",
           time.time() - keep_days * 86400)
