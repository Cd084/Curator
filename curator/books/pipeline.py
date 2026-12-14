"""Audiobook drops: identify -> (review) -> build .m4b -> Plex metadata.

Two sources feed it:
* the audiobook inbox: sources are quarantined once the book is built;
* the legacy library (BOOKS_LEGACY): read only, so the old Plex library keeps
  working until you delete it yourself.
"""

from __future__ import annotations

import os
import shutil
import threading
import time

from .. import db, fsutil, quarantine
from ..config import cfg
from . import audible, build, identify, probe


def _base(mode: str) -> str:
    return cfg.books_legacy if mode == "legacy" else cfg.books_inbox


def _infos(unit: dict) -> list:
    infos = [probe.file_info(f) for f in unit["files"] if os.path.exists(f)]
    return probe.order_files([i for i in infos if i.duration > 0])


def _review(unit: dict, mode: str, h: dict, guess: dict, cands: list, reason: str, drop: str) -> int:
    data = {"unit": unit, "mode": mode, "hints": h, "guess": guess, "candidates": cands}
    title = f"{guess.get('author') or '?'} - {guess.get('title') or os.path.basename(unit['path'])}"
    now = time.time()
    r = db.one("SELECT id FROM reviews WHERE kind='book' AND status='pending' AND drop_path=? AND title=?", drop, title)
    for x in db.q("SELECT id, data FROM reviews WHERE kind='book' AND status='pending'"):
        if db.jload(x["data"])["unit"]["path"] == unit["path"]:
            r = x
    if r:
        db.run("UPDATE reviews SET title=?, reason=?, data=?, updated=? WHERE id=?",
               title, reason, db.jdump(data), now, r["id"])
        return r["id"]
    return db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book',?,?,?,?,?,?)",
                  drop, title, reason, db.jdump(data), now, now)


def _meta_from(c: dict, guess_title: str = "") -> dict:
    full = audible.book(c["asin"]) or c
    for k, v in c.items():
        full.setdefault(k, v)
    authors = full.get("authors") or [{"name": "Unknown Author"}]
    series = (full.get("series") or [{}])[0]
    year = (full.get("release") or "")[:4]
    return {
        "asin": full["asin"], "title": identify.clean_title(full["title"], full.get("subtitle", ""), guess_title),
        "subtitle": full.get("subtitle", ""),
        "author": identify.flip_name(authors[0]["name"]), "author_asin": authors[0].get("asin"),
        "authors": [a["name"] for a in authors], "narrator": ", ".join(_narrators(full.get("narrators") or [])),
        "series": series.get("name", ""), "series_index": series.get("position", ""),
        "year": year if year.isdigit() else "", "summary": full.get("summary", ""),
        "publisher": full.get("publisher", ""), "cover": full.get("cover", ""),
        "runtime_min": full.get("runtime_min") or 0, "genres": full.get("genres") or [],
    }


def seed_from_candidate(c: dict, guess_title: str = "") -> dict:
    """An Audible candidate as values for the manual-entry form, so the user
    can start from it and fix what doesn't fit their copy."""
    authors = c.get("authors") or [{"name": ""}]
    series = (c.get("series") or [{}])[0]
    year = (c.get("release") or "")[:4]
    return {
        "title": identify.clean_title(c.get("title", ""), c.get("subtitle", ""), guess_title),
        "author": identify.flip_name(authors[0].get("name", "")),
        "narrator": ", ".join(_narrators(c.get("narrators") or [])),
        "series": series.get("name", ""), "series_index": series.get("position", ""),
        "year": year if year.isdigit() else "", "publisher": c.get("publisher", ""),
        "summary": c.get("summary", ""), "cover_url": c.get("cover", ""), "asin": c.get("asin", ""),
        "genres": ", ".join(c.get("genres") or []),
    }


def _narrators(names: list[str]) -> list[str]:
    """Drop role credits like 'John Scalzi - introduction' when there are
    real narrators too."""
    plain = [n for n in names if " - " not in n]
    return plain or [n.split(" - ")[0] for n in names]


def _existing(meta: dict) -> dict | None:
    r = db.one("SELECT * FROM books WHERE asin=? ORDER BY id DESC", meta["asin"]) if meta["asin"] else None
    if r and os.path.exists(r["path"]):
        return {"path": r["path"], "bitrate": r["bitrate"] or 0, "duration": r["duration"] or 0, "id": r["id"]}
    _, final = build.target_paths(meta)
    if os.path.exists(final):
        fi = probe.file_info(final)
        return {"path": final, "bitrate": fi.bitrate, "duration": fi.duration, "id": None}
    return None


def manual_meta(m: dict) -> dict:
    """Metadata typed in on the review page (no Audible match needed)."""
    def g(k):
        return (m.get(k) or "").strip()
    if not g("title") or not g("author"):
        raise ValueError("title and author are required")
    year = g("year")[:4]
    return {
        "asin": g("asin").upper(), "title": g("title"), "subtitle": "", "author": identify.flip_name(g("author")),
        "author_asin": None, "authors": [g("author")], "narrator": g("narrator"), "series": g("series"),
        "series_index": g("series_index"), "year": year if year.isdigit() else "", "summary": g("summary"),
        "publisher": g("publisher"), "cover": g("cover_url"), "runtime_min": 0,
        "genres": [x.strip() for x in g("genres").split(",") if x.strip()],
        "author_image": g("author_image"), "author_bio": g("author_bio"), "manual": True,
    }


def process(unit: dict, mode: str, drop: str, ctx=None, asin: str = "", review_id: int | None = None,
            manual: dict | None = None) -> dict:
    step = (lambda m, f=None: ctx.step(m, f)) if ctx else (lambda m, f=None: None)
    step(f"Reading {len(unit['files'])} audio file(s)", 0.01)
    infos = _infos(unit)
    if not infos:
        raise RuntimeError("no playable audio files")
    minutes = sum(i.duration for i in infos) / 60
    h = identify.hints(unit, infos, _base(mode))
    if manual:
        chosen = None
    elif asin:
        step(f"Fetching Audible book {asin}", 0.02)
        b = audible.book(asin)
        if not b:
            raise ValueError(f"Audible has no book {asin}")
        chosen = b
    else:
        from .. import llm
        step("Reading folder and file names" + (" (local AI)" if llm.enabled() else ""), 0.02)
        guess = identify.parse(h)
        step(f"Audible lookup: '{guess.get('title', '')}' by {guess.get('author') or '?'}", 0.03)
        cands = identify.candidates(guess, minutes, h.get("asin", ""))
        step(f"Comparing {len(cands)} Audible result(s)", 0.04)
        chosen, reason = identify.decide(cands, cfg.book_auto_score, guess.get("author", ""))
        if chosen is None:
            step(f"Sent to review: {reason}", 1.0)
            rid = _review(unit, mode, h, guess, cands, reason, drop)
            return {"review": rid, "reason": reason}

    if manual:
        meta = manual_meta(manual)
        if meta["author_image"] or meta["author_bio"]:
            db.put(f"author_override:{meta['author']}", {"image": meta["author_image"], "bio": meta["author_bio"]})
    else:
        step(f"Audible match: {chosen.get('title')} ({chosen.get('asin')}), fetching details", 0.04)
        meta = _meta_from(chosen, "" if asin else guess.get("title", ""))
    ratio = (min(minutes, meta["runtime_min"]) / max(minutes, meta["runtime_min"])) if meta["runtime_min"] else 1
    if ratio < 0.9:
        # Probably a different edition/recording than Audible's: their
        # narrator may be wrong, so use what the files say instead.
        meta["narrator"] = infos[0].tags.get("composer", "") if infos else ""
    plan = build.encode_plan(infos)
    step("Checking for a copy already in the library", 0.045)
    old = _existing(meta)
    if old:
        new_br = plan["src_kbps"] * 1000 if plan["copy"] else plan["kbps"] * 1000
        complete = minutes * 60 >= old["duration"] * 0.97
        better = complete and (new_br > old["bitrate"] * 1.1 or minutes * 60 > old["duration"] * 1.03)
        if not better:
            _done_source(unit, mode, f"duplicate of {old['path']} (kept: same or better quality)", old["path"])
            _close_review(review_id)
            db.event("books", f"Skipped duplicate: {meta['author']} - {meta['title']}")
            return {"duplicate_of": old["path"]}

    step("Downloading cover art", 0.046)
    meta["cover_bytes"] = build.fetch_cover(meta["cover"])
    if not meta["cover_bytes"]:
        c = probe.cover_file(unit["path"] if os.path.isdir(unit["path"]) else os.path.dirname(unit["path"]))
        if c:
            meta["cover_bytes"] = open(c, "rb").read()
    if not meta["cover_bytes"]:
        meta["cover_bytes"] = probe.embedded_cover(infos[0].path)
    step("Fetching chapter list", 0.048)
    chapters = build.choose_chapters(infos, audible.chapters(meta["asin"]) if meta["asin"] else None)

    def prog(f, msg=None):
        if ctx:
            if msg and "%" not in msg:
                ctx.step(msg, 0.05 + 0.9 * f)  # a new stage: show it now
            else:
                ctx.progress(0.05 + 0.9 * f, msg)

    if old:  # the new copy is better: move the old one aside first
        quarantine.hold("books", old["path"], "replaced by a better copy", winner=unit["path"])
        if old["id"]:
            db.run("DELETE FROM books WHERE id=?", old["id"])
    final = build.build(infos, meta, chapters, prog)
    out = probe.file_info(final)
    db.run("INSERT INTO books(asin,title,author,author_asin,narrator,series,path,source_path,bitrate,duration,"
           "genres,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", meta["asin"], meta["title"], meta["author"],
           meta["author_asin"], meta["narrator"], meta["series"], final, unit["path"], out.bitrate, out.duration,
           db.jdump(meta.get("genres") or []), time.time())
    if mode != "legacy":
        step("Moving the source files to quarantine", 0.97)
    _done_source(unit, mode, "source of a built audiobook", final)
    _close_review(review_id)
    db.event("books", f"Added {meta['author']} - {meta['title']}" + (" (replaced a worse copy)" if old else ""))
    return {"path": final, "chapters": len(chapters), "copy": plan["copy"], "kbps": plan["kbps"]}


def _close_review(review_id: int | None) -> None:
    if review_id:
        db.run("UPDATE reviews SET status='resolved', updated=? WHERE id=?", time.time(), review_id)


def _done_source(unit: dict, mode: str, reason: str, winner: str) -> None:
    if mode == "legacy":
        db.run("INSERT INTO drops(path,kind,sig,status,note,updated) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(path) DO UPDATE SET status=excluded.status, note=excluded.note, updated=excluded.updated",
               unit["path"], "legacy", "", "done", reason, time.time())
        return
    if os.path.isdir(unit["path"]):
        quarantine.hold("books", unit["path"], reason, winner=winner)
    else:
        for f in unit["files"]:
            if os.path.exists(f):
                quarantine.hold("books", f, reason, winner=winner)


_finish_lock = threading.Lock()


def _failed_key(drop: str) -> str:
    return f"book_drop_failed:{drop}"


def clear_failed(drop: str) -> None:
    db.put(_failed_key(drop), [])


def mark_failed(drop: str, unit_path: str) -> None:
    """A book of this drop failed: its files stay in the inbox for Retry."""
    with _finish_lock:
        failed = db.get(_failed_key(drop)) or []
        if unit_path not in failed:
            db.put(_failed_key(drop), failed + [unit_path])


def _busy(drop: str, job_id: int | None) -> bool:
    """Another job is still working on this drop (it finishes the drop when
    it ends). A reviewed or split book counts only while its files are
    still in the inbox: once moved, its job has nothing left to do here."""
    for j in db.q("SELECT id, kind, params FROM jobs WHERE status IN ('queued','running') "
                  "AND kind IN ('book_drop','book_one')"):
        if j["id"] == job_id:
            continue
        p = db.jload(j["params"], {})
        if p.get("drop") != drop or p.get("mode", "inbox") != "inbox":
            continue
        if j["kind"] == "book_drop" or any(os.path.exists(f) for f in p.get("unit", {}).get("files", [])):
            return True
    return False


def finish_drop(drop: str, job_id: int | None = None) -> None:
    """Close an inbox drop once nothing in it is waiting: every book was
    built, skipped as a duplicate or dismissed. What is left then (covers,
    cue sheets, unplayable audio) goes to quarantine with the folder, so
    the inbox empties. Books waiting for review or that failed keep it."""
    with _finish_lock:
        if _busy(drop, job_id):
            return
        pending = db.one("SELECT COUNT(*) n FROM reviews WHERE kind='book' AND status='pending' AND drop_path=?",
                         drop)["n"]
        failed = [u for u in db.get(_failed_key(drop)) or [] if os.path.exists(u)]
        if pending:
            status, note = "review", f"{pending} book(s) waiting for review"
        elif failed:
            status, note = "stuck", f"{len(failed)} book(s) failed; files kept for Retry"
        else:
            status, note = "done", ""
            clear_failed(drop)
            if os.path.exists(drop):
                if _only_empty_dirs(drop):
                    shutil.rmtree(drop, ignore_errors=True)
                else:
                    quarantine.hold("books", drop, "import leftovers")
        db.run("UPDATE drops SET status=?, note=?, sig=?, updated=? WHERE path=?", status, note,
               fsutil.current_sig(drop), time.time(), drop)


def dismiss(review: dict) -> None:
    """The user dismissed a book: its files go to quarantine (restorable),
    or for a legacy book it is marked done so the migration skips it."""
    data = db.jload(review["data"])
    _done_source(data["unit"], data["mode"], "review dismissed", "")
    if data["mode"] != "legacy":
        finish_drop(review["drop_path"])


def plex_pending(plex, ctx=None) -> dict:
    """Refresh Plex for newly built books, then set author photo + bio, the
    book summary and its genres."""
    from .. import artistinfo
    rows = db.q("SELECT * FROM books WHERE plex_done=0")
    if not rows or not plex.enabled:
        return {"pending": len(rows)}
    sec = plex.section_for(cfg.books_library)
    if not sec:
        return {"pending": len(rows), "note": "no Plex library points at BOOKS_LIBRARY yet"}
    for r in rows:
        plex.refresh(sec["key"], os.path.dirname(r["path"]))
    plex.wait_scan(sec["key"], timeout=900)
    authors_done: set[str] = set()
    ok = 0
    for n, r in enumerate(rows):
        if ctx:
            ctx.progress(n / len(rows), f"Plex metadata: {r['author']} - {r['title']}")
        album = plex.album_by_folder(sec["key"], os.path.dirname(r["path"]), r["title"])
        if not album:
            continue
        bk = audible.book(r["asin"]) if r["asin"] else None
        summary = (bk or {}).get("summary") or _tag_summary(r["path"])
        if summary:
            plex.edit(album["ratingKey"], 9, sec["key"], summary=summary)
        genres = db.jload(r["genres"], None)
        if genres is None and bk:
            genres = bk.get("genres") or []
        plex.set_tags(album["ratingKey"], 9, sec["key"], "genre", build.genre_list(genres))
        if r["author"] not in authors_done:
            arts = [a for a in plex.find(sec["key"], 8, r["author"]) if a.get("title") == r["author"]]
            if arts:
                info = {k: v for k, v in (db.get(f"author_override:{r['author']}") or {}).items() if v}
                if r["author_asin"] and not (info.get("image") and info.get("bio")):
                    au = audible.author(r["author_asin"]) or {}
                    info = {"image": info.get("image") or au.get("image"), "bio": info.get("bio") or au.get("bio")}
                if not info.get("image") or not info.get("bio"):
                    ol = artistinfo.openlibrary_author(r["author"])
                    info = {"image": info.get("image") or ol.get("image"), "bio": info.get("bio") or ol.get("bio")}
                artistinfo.apply_to_plex(plex, sec["key"], arts[0], info, force=True)
                authors_done.add(r["author"])
        db.run("UPDATE books SET plex_done=1 WHERE id=?", r["id"])
        ok += 1
    return {"pending": len(rows), "updated": ok}


def update_genres(ctx=None) -> dict:
    """Fetch Audible's broad genres for every .m4b in the library and write
    them into the file ("Audiobook" stays first). Books without an ASIN
    (typed in by hand) keep what they have. Changed books get their Plex
    metadata redone."""
    from ..jobs import Cancelled
    lib = os.path.abspath(cfg.books_library)
    files = []
    for root, _, names in os.walk(lib):
        files += [os.path.join(root, n) for n in names if n.lower().endswith(".m4b")]
    files.sort()
    rows = {os.path.abspath(r["path"]): r for r in db.q("SELECT id, path, asin FROM books")}
    stats = {"files": len(files), "updated": 0, "unchanged": 0, "no_asin": 0, "no_genres": 0, "errors": 0}
    loose: set[str] = set()  # folders of books Curator has no record of
    for n, path in enumerate(files):
        if ctx:
            ctx.progress(n / max(1, len(files)), f"Genres: {os.path.relpath(path, lib)}")
        r = rows.get(os.path.abspath(path))
        asin = (r["asin"] if r else "") or build.read_asin(path)
        if not asin:
            stats["no_asin"] += 1
            continue
        try:
            bk = audible.book(asin)
            genres = (bk or {}).get("genres") or []
            if not genres:
                stats["no_genres"] += 1
                continue
            changed = build.set_genres(path, genres)
        except Cancelled:
            raise
        except Exception as e:
            stats["errors"] += 1
            db.event("books", f"Genres for {os.path.relpath(path, lib)}: {e}", "error")
            continue
        stats["updated" if changed else "unchanged"] += 1
        if r:
            db.run("UPDATE books SET genres=?" + (", plex_done=0" if changed else "") + " WHERE id=?",
                   db.jdump(genres), r["id"])
        elif changed:
            loose.add(os.path.dirname(path))
    stats["plex_folders"] = len(loose)
    if loose:
        from ..plex import Plex
        if Plex().enabled:
            Plex().refresh_folders(sorted(loose))
    db.event("books", f"Genres: {stats['updated']} updated, {stats['unchanged']} already right, "
                      f"{stats['no_asin']} without ASIN, {stats['no_genres']} with no Audible genres")
    return stats


def _only_empty_dirs(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    for _, _, files in os.walk(path):
        if files:
            return False
    return True


def _tag_summary(path: str) -> str:
    try:
        from mutagen.mp4 import MP4
        t = MP4(path).tags or {}
        return str((t.get("ldes") or t.get("desc") or [""])[0])
    except Exception:
        return ""
