"""Job handlers, inbox watching and the schedule."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime

from . import artistinfo, db, fsutil, jobs, quarantine
from .config import cfg
from .jobs import handler
from .plex import Plex

log = logging.getLogger("curator.service")


def _plex_refresh(folders: list[str]) -> None:
    try:
        Plex().refresh_folders(folders)
    except Exception as e:
        db.event("plex", f"Plex refresh failed: {e}", "warn")


# --- music ------------------------------------------------------------------

def _drop_failed(drop: str, e: Exception) -> None:
    db.run("UPDATE drops SET status='failed', note=?, sig=?, updated=? WHERE path=?", str(e)[:300],
           fsutil.current_sig(drop), time.time(), drop)


@handler("music_import", "music")
def h_music_import(ctx, p):
    from .music import importer
    try:
        res = importer.import_drop(p["drop"], ctx)
    except jobs.Cancelled:
        _drop_failed(p["drop"], Exception("cancelled"))
        raise
    except Exception as e:
        _drop_failed(p["drop"], e)
        raise
    _plex_refresh(res["folders"])
    _artists_after_import(res["folders"])
    return res


@handler("music_review", "music")
def h_music_review(ctx, p):
    from .music import importer
    res = importer.apply_review(p["review_id"], p["action"], p.get("mbid", ""), ctx)
    _plex_refresh(res["folders"])
    _artists_after_import(res["folders"])
    return res


@handler("music_tracks", "music")
def h_music_tracks(ctx, p):
    from .music import importer
    res = importer.tracks_review(p["review_id"], ctx)
    _plex_refresh(res["folders"])
    _artists_after_import(res["folders"])
    return res


@handler("music_tracks_all", "music")
def h_music_tracks_all(ctx, p):
    """Try "match tracks one by one" on every pending music review."""
    from .music import importer
    rows = db.q("SELECT id, title, data FROM reviews WHERE kind='music' AND status='pending' ORDER BY id")
    rows = [r for r in rows if not db.jload(r["data"]).get("tracks_tried")]
    total = {"imported": 0, "left": 0, "reviews": len(rows)}
    folders: set[str] = set()
    for n, r in enumerate(rows):
        ctx.step(f"Review {n + 1} of {len(rows)}: {r['title']}", n / max(1, len(rows)))
        try:
            res = importer.tracks_review(r["id"])
        except jobs.Cancelled:
            raise
        except Exception as e:
            log.warning("tracks for review %s: %s", r["id"], e)
            continue
        total["imported"] += res["imported"]
        total["left"] += res["left"]
        folders.update(res["folders"])
    _plex_refresh(sorted(folders))
    _artists_after_import(sorted(folders))
    return total


@handler("music_lookup", "music")
def h_music_lookup(ctx, p):
    from .music import importer
    return importer.recheck_review(p["review_id"], p["mbid"])


@handler("music_search", "music")
def h_music_search(ctx, p):
    from .music import importer
    return importer.search_review(p["review_id"], p.get("artist", ""), p.get("album", ""))


@handler("music_sync", "music")
def h_music_sync(ctx, p):
    from .music import beetsenv, library
    return library.sync(beetsenv.setup(), ctx)


@handler("music_scan", "music")
def h_music_scan(ctx, p):
    from .music import beetsenv, dedupe, library
    lib = beetsenv.setup()
    ctx.progress(0.0, "Syncing with disk first", force=True)
    library.sync(lib, None)
    return dedupe.scan_library(lib, ctx)


@handler("music_resolve_dupes", "music")
def h_music_resolve(ctx, p):
    from .music import beetsenv, dedupe
    res = dedupe.resolve_report(beetsenv.setup(), p.get("ids"), ctx)
    _plex_refresh(res["folders"])
    return res


@handler("music_consolidate", "music")
def h_music_consolidate(ctx, p):
    from .music import beetsenv, dedupe
    folders = dedupe.consolidate_split(beetsenv.setup(), p["split_id"])
    _plex_refresh(folders)
    return {"folders": folders}


@handler("music_artist_art", "music")
def h_artist_art(ctx, p):
    from .music import beetsenv
    plex = Plex()
    sec = plex.section_for(cfg.music_library)
    if not sec:
        raise RuntimeError("no Plex library points at MUSIC_LIBRARY")
    return artistinfo.fill_music_artists(plex, sec["key"], beetsenv.setup(), p.get("names"), ctx)


def _artists_after_import(folders: list[str]) -> None:
    root = os.path.abspath(cfg.music_library)
    names = set()
    for f in folders:
        rel = os.path.relpath(os.path.abspath(f), root)
        if not rel.startswith(".."):
            names.add(rel.split(os.sep)[0])
    if names and Plex().enabled:
        # Plex needs a moment to scan; the job waits in the queue behind others.
        def later():
            time.sleep(180)
            jobs.submit("music_artist_art", "Artist photos & bios (new imports)", {"names": sorted(names)})
        threading.Thread(target=later, daemon=True).start()


# --- books ------------------------------------------------------------------

@handler("book_drop", "books")
def h_book_drop(ctx, p):
    from .books import pipeline, probe
    if not os.path.exists(p["drop"]):
        _drop_failed(p["drop"], Exception("gone"))
        return {"books": []}
    units = probe.find_books(p["drop"], drop=True) if os.path.isdir(p["drop"]) else [{"path": p["drop"], "files": [p["drop"]]}]
    pipeline.clear_failed(p["drop"])  # a fresh look at the whole drop (also what Retry does)
    out = []
    for n, u in enumerate(units):
        ctx.progress(n / max(1, len(units)), f"Book {n + 1} of {len(units)}", force=True)
        try:
            out.append(pipeline.process(u, "inbox", p["drop"], ctx))
        except jobs.Cancelled:
            raise
        except Exception as e:
            db.event("books", f"{os.path.basename(u['path'])}: {e}", "error")
            out.append({"error": str(e), "path": u["path"]})
            pipeline.mark_failed(p["drop"], u["path"])
    pipeline.finish_drop(p["drop"], ctx.id)
    return {"books": out}


@handler("book_one", "books")
def h_book_one(ctx, p):
    from .books import pipeline
    try:
        res = pipeline.process(p["unit"], p["mode"], p["drop"], ctx, asin=p.get("asin", ""),
                               review_id=p.get("review_id"), manual=p.get("manual"))
    except BaseException:
        if p["mode"] == "inbox":
            pipeline.mark_failed(p["drop"], p["unit"]["path"])
        raise
    if p["mode"] == "inbox":
        pipeline.finish_drop(p["drop"], ctx.id)
    return res


@handler("book_research", "quick")
def h_book_research(ctx, p):
    """New Audible search for a review with what the user typed: any of
    title, author, narrator, publisher, series, keywords."""
    from .books import identify
    r = db.one("SELECT * FROM reviews WHERE id=?", p["review_id"])
    data = db.jload(r["data"])
    fields = {k: (p.get(k) or "").strip() for k in identify.SEARCH_FIELDS}
    data["search"] = fields
    data["candidates"] = identify.manual_search(fields, data["hints"]["minutes"])
    data["searched_at"] = time.time()
    db.run("UPDATE reviews SET data=?, updated=? WHERE id=?", db.jdump(data), time.time(), p["review_id"])
    return {"candidates": len(data["candidates"])}


@handler("books_migrate", "books")
def h_books_migrate(ctx, p):
    """Queue every book in the legacy library (read-only source)."""
    from .books import probe
    if not cfg.books_legacy or not os.path.isdir(cfg.books_legacy):
        raise RuntimeError("BOOKS_LEGACY is not set or not mounted")
    units = probe.find_books(cfg.books_legacy)
    done = {r["path"] for r in db.q("SELECT path FROM drops WHERE kind='legacy' AND status='done'")}
    done |= {r["source_path"] for r in db.q("SELECT source_path FROM books")}
    pending = {db.jload(r["data"])["unit"]["path"] for r in
               db.q("SELECT data FROM reviews WHERE kind='book' AND status='pending'")}
    queued = 0
    limit = int(p.get("limit") or 0)
    for u in units:
        if u["path"] in done or u["path"] in pending:
            continue
        jobs.submit("book_one", f"Migrate {os.path.relpath(u['path'], cfg.books_legacy)}",
                    {"unit": u, "mode": "legacy", "drop": cfg.books_legacy})
        queued += 1
        if limit and queued >= limit:
            break
    db.event("books", f"Queued {queued} legacy audiobook(s) for migration")
    return {"found": len(units), "queued": queued}


@handler("books_recheck", "books")
def h_books_recheck(ctx, p):
    """Re-measure the files of every pending book review. Where the length
    was wrong (bad MP3 headers), run the book again: it either matches on
    its own now or the review is refreshed with the right length."""
    from .books import probe
    rows = db.q("SELECT id, drop_path, data FROM reviews WHERE kind='book' AND status='pending'")
    requeued = []
    for n, r in enumerate(rows):
        d = db.jload(r["data"])
        ctx.progress(n / max(1, len(rows)), f"Measuring {os.path.basename(d['unit']['path'])}")
        files = [f for f in d["unit"]["files"] if os.path.exists(f)]
        if not files:
            continue
        minutes = round(sum(probe.file_info(f).duration for f in files) / 60)
        was = d["hints"].get("minutes") or 0
        if abs(minutes - was) > max(2, 0.05 * minutes):
            jobs.submit("book_one", f"Re-check {os.path.basename(d['unit']['path'])} ({was} → {minutes} min)",
                        {"unit": d["unit"], "mode": d["mode"], "drop": r["drop_path"], "review_id": r["id"]},
                        priority=jobs.PRIORITY_USER)
            requeued.append(r["id"])
    db.event("books", f"Re-checked {len(rows)} pending book review(s): {len(requeued)} had the wrong length, re-run")
    return {"reviews": len(rows), "requeued": len(requeued)}


@handler("books_genres", "books")
def h_books_genres(ctx, p):
    """Fetch genres for the whole library, then push changed books to Plex."""
    from .books import pipeline
    res = pipeline.update_genres(ctx)
    if db.one("SELECT 1 FROM books WHERE plex_done=0") and Plex().enabled:
        jobs.submit("books_plex", "Plex metadata for audiobooks")
    return res


@handler("books_plex", "music")  # short; shares the music lane so book builds aren't held up
def h_books_plex(ctx, p):
    from .books import pipeline
    return pipeline.plex_pending(Plex(), ctx)


# --- housekeeping -------------------------------------------------------------

@handler("purge", "music")
def h_purge(ctx, p):
    n = quarantine.purge_expired()
    jobs.prune_history()
    return {"purged": n}


# --- inbox watching -------------------------------------------------------------

def _gather_loose_music(inbox: str) -> None:
    """Loose files in the music inbox root go into a dated folder so each
    drop is a folder (a mix of singles is then matched track by track)."""
    from .music.beetsenv import is_audio
    loose = [f for f in os.listdir(inbox) if os.path.isfile(os.path.join(inbox, f)) and is_audio(f)
             and time.time() - os.path.getmtime(os.path.join(inbox, f)) > cfg.settle_seconds]
    if not loose:
        return
    dest = os.path.join(inbox, f"Loose files {datetime.now():%Y-%m-%d %H%M}")
    os.makedirs(dest, exist_ok=True)
    for f in loose:
        os.rename(os.path.join(inbox, f), os.path.join(dest, f))


def _drop_job_active(path: str) -> bool:
    for r in db.q("SELECT params FROM jobs WHERE status IN ('queued','running') AND kind IN ('music_import','book_drop')"):
        if db.jload(r["params"]).get("drop") == path:
            return True
    return False


def scan_inboxes() -> None:
    for kind, inbox, job in (("music", cfg.music_inbox, "music_import"), ("book", cfg.books_inbox, "book_drop")):
        if not inbox or not os.path.isdir(inbox):
            continue
        try:
            if kind == "music":
                _gather_loose_music(inbox)
            entries = [os.path.join(inbox, e) for e in os.listdir(inbox) if not e.startswith(".")]
        except OSError as e:
            log.warning("inbox %s: %s", inbox, e)
            continue
        for path in entries:
            try:
                sig, newest = fsutil.signature(path)
            except OSError:
                continue
            if time.time() - newest < cfg.settle_seconds:
                continue  # still being copied
            row = db.one("SELECT * FROM drops WHERE path=?", path)
            if row and row["status"] == "queued" and _drop_job_active(path):
                continue  # being imported right now; Curator's own moves change the signature
            if row and row["sig"] == sig and row["status"] in ("review", "stuck", "done", "failed"):
                continue
            if row and row["status"] == "review" and row["sig"] != sig:
                # Files changed while waiting for review: start over.
                db.run("UPDATE reviews SET status='dismissed' WHERE drop_path=? AND status='pending'", path)
            db.run("INSERT INTO drops(path,kind,sig,status,updated) VALUES(?,?,?,?,?) ON CONFLICT(path) DO "
                   "UPDATE SET sig=excluded.sig, status='queued', note='', updated=excluded.updated",
                   path, kind, sig, "queued", time.time())
            jobs.submit(job, f"Import {os.path.basename(path)}", {"drop": path})


def _scheduler() -> None:
    last_sync_day = db.get("last_sync_day", "")
    if not last_sync_day:
        # First start: read the existing library into the catalogue now
        # (read-only); the nightly jobs start tomorrow.
        last_sync_day = datetime.now().strftime("%Y-%m-%d")
        db.put("last_sync_day", last_sync_day)
        jobs.submit("music_sync", "First library sync (reads tags, changes nothing)")
    last_purge = 0.0
    last_books_plex = 0.0
    while True:
        try:
            scan_inboxes()
            now = datetime.now()
            if cfg.sync_at and now.strftime("%H:%M") >= cfg.sync_at and last_sync_day != now.strftime("%Y-%m-%d"):
                last_sync_day = now.strftime("%Y-%m-%d")
                db.put("last_sync_day", last_sync_day)
                jobs.submit("music_sync", "Nightly library sync")
                if Plex().enabled:
                    jobs.submit("music_artist_art", "Nightly artist photos & bios")
            if time.time() - last_purge > 3600:
                last_purge = time.time()
                jobs.submit("purge", "Purge expired quarantine")
            if time.time() - last_books_plex > 600 and db.one("SELECT 1 FROM books WHERE plex_done=0"):
                last_books_plex = time.time()
                jobs.submit("books_plex", "Plex metadata for new audiobooks")
        except Exception:
            log.exception("scheduler")
        time.sleep(max(15, cfg.inbox_poll_seconds))


def _clean_tmp() -> None:
    """Half-written .m4b files from builds interrupted by a restart."""
    tmp = os.path.join(cfg.books_library, ".curator-tmp")
    try:
        for f in os.listdir(tmp):
            os.remove(os.path.join(tmp, f))
    except OSError:
        pass


def start() -> None:
    db.init()
    cfg.apply_overrides(db.get("settings", {}))
    for d in (cfg.music_inbox, cfg.books_inbox, cfg.music_quarantine, cfg.books_quarantine):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            log.warning("cannot create %s: %s", d, e)
    _clean_tmp()
    jobs.start_workers()
    threading.Thread(target=_scheduler, name="scheduler", daemon=True).start()
