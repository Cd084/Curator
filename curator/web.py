"""Web UI (Flask)."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import shutil
import time

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for

from . import BUILT, COMMIT, __version__, db, jobs, quarantine, version_label
from .config import cfg
from .plex import Plex

app = Flask(__name__)
app.jinja_env.filters["fromjson"] = json.loads
app.jinja_env.filters["basename"] = os.path.basename


def _secret_key() -> str:
    k = db.get("secret_key")
    if not k:
        k = secrets.token_hex(32)
        db.put("secret_key", k)
    return k


def init_app() -> None:
    if not app.secret_key:
        app.secret_key = _secret_key()
        app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)


@app.before_request
def _auth():
    init_app()
    if request.endpoint in ("login", "healthz", "static"):
        return None
    if cfg.admin_password and not session.get("ok"):
        if request.path.startswith("/api/"):
            abort(401)
        return redirect(url_for("login", next=request.path))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    err = ""
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), cfg.admin_password):
            session["ok"] = True
            session.permanent = True
            nxt = request.args.get("next", "/")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        err = "Wrong password"
        time.sleep(1)
    return render_template("login.html", err=err)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/api/version")
def api_version():
    return jsonify(version=__version__, commit=COMMIT, built=BUILT)


@app.route("/healthz")
def healthz():
    return "ok"


@app.context_processor
def _globals():
    counts = {r["kind"]: r["n"] for r in db.q("SELECT kind, COUNT(*) n FROM reviews WHERE status='pending' GROUP BY kind")}
    return {"version": version_label(), "asset_v": COMMIT or __version__, "commit": COMMIT, "built": BUILT,
            "review_counts": counts, "auth": bool(cfg.admin_password),
            "fmt_time": _fmt_time, "fmt_ago": _fmt_ago, "fmt_dur": _fmt_dur}


def _fmt_time(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _fmt_dur(s):
    s = int(max(0, s or 0))
    if s >= 3600:
        return f"{s // 3600}h {s % 3600 // 60}m"
    if s >= 60:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s}s"


def _fmt_ago(ts):
    if not ts:
        return ""
    s = time.time() - ts
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


def _disk(path: str) -> dict | None:
    try:
        u = shutil.disk_usage(path)
        return {"free": u.free, "total": u.total, "pct": round(100 * u.used / u.total)}
    except OSError:
        return None


# --- dashboard ------------------------------------------------------------------

@app.route("/")
def dashboard():
    drops = db.q("SELECT * FROM drops WHERE kind IN ('music','book') AND status != 'done' ORDER BY updated DESC LIMIT 50")
    active, queued_total = active_jobs(10)
    events = db.q("SELECT * FROM events ORDER BY id DESC LIMIT 40")
    held = db.one("SELECT COUNT(*) n FROM quarantine WHERE status='held'")["n"]
    dupes = db.one("SELECT COUNT(*) n FROM dupes WHERE status='open'")["n"]
    books = db.one("SELECT COUNT(*) n FROM books")["n"]
    disks = {"Music": _disk(cfg.music_library), "Audiobooks": _disk(cfg.books_library)}
    paths = {"Music inbox": cfg.music_inbox, "Audiobook inbox": cfg.books_inbox}
    return render_template("dashboard.html", drops=drops, active=active, queued_total=queued_total, events=events,
                           running_ids=",".join(str(j["id"]) for j in active if j["status"] == "running"),
                           held=held, dupes=dupes, books=books, disks=disks, paths=paths,
                           scan=db.get("scan_summary"), synced=db.get("library_synced"))


def active_jobs(queued_limit: int = 50) -> tuple[list[dict], int]:
    """Running jobs plus the first queued ones, with how many wait ahead."""
    running = [dict(r) for r in db.q("SELECT id, kind, lane, title, status, progress, message, created, started, beat "
                                     "FROM jobs WHERE status='running' ORDER BY id")]
    queued_rows = db.q("SELECT id, kind, lane, title, status, progress, message, created, started, beat, priority "
                       "FROM jobs WHERE status='queued' ORDER BY lane, COALESCE(priority,0) DESC, id")
    seen: dict[str, int] = {}
    queued = []
    for r in queued_rows:
        d = dict(r)
        d["ahead"] = seen.get(d["lane"], 0)
        seen[d["lane"]] = d["ahead"] + 1
        if len(queued) < queued_limit:
            queued.append(d)
    queued.sort(key=lambda d: (-(d.get("priority") or 0), d["id"]))
    return running + queued, len(queued_rows)


@app.route("/api/status")
def api_status():
    jobs_, queued_total = active_jobs()
    counts = {r["kind"]: r["n"] for r in db.q("SELECT kind, COUNT(*) n FROM reviews WHERE status='pending' GROUP BY kind")}
    return jsonify(now=time.time(), version=__version__, commit=COMMIT, jobs=jobs_, queued=queued_total, reviews=counts)


@app.post("/drops/retry")
def drop_retry():
    db.run("UPDATE drops SET sig='' WHERE path=?", request.form["path"])
    return redirect(url_for("dashboard"))


# --- review -----------------------------------------------------------------------

@app.route("/review")
def review_list():
    kind = request.args.get("kind", "")
    rows = db.q("SELECT * FROM reviews WHERE status='pending'" + (" AND kind=?" if kind else "") + " ORDER BY id",
                *([kind] if kind else []))
    working = _review_jobs()
    running = ",".join(str(r["id"]) for r in db.q("SELECT id FROM jobs WHERE status='running' ORDER BY id"))
    return render_template("review_list.html", rows=rows, kind=kind, working=working, running_ids=running)


def _review_jobs() -> dict[int, dict]:
    """review id -> the job working on it (queued or running)."""
    out: dict[int, dict] = {}
    for r in db.q("SELECT * FROM jobs WHERE status IN ('queued','running') AND kind IN "
                  "('music_review','music_tracks','book_one','book_research','music_lookup','music_search') ORDER BY id"):
        rid = db.jload(r["params"]).get("review_id")
        if rid:
            out[rid] = dict(r)
    return out


def _waiting_on(job: dict | None) -> dict | None:
    if not job:
        return None
    info = {"id": job["id"], "title": job["title"], "status": job["status"], "message": job["message"] or ""}
    if job["status"] == "queued":
        ahead = db.one("SELECT COUNT(*) n FROM jobs WHERE lane=? AND status='queued' AND "
                       "(COALESCE(priority,0) > ? OR (COALESCE(priority,0) = ? AND id < ?))",
                       job["lane"], job["priority"] or 0, job["priority"] or 0, job["id"])["n"]
        running = db.one("SELECT title, message FROM jobs WHERE lane=? AND status='running' LIMIT 1", job["lane"])
        info["ahead"] = ahead
        info["after"] = dict(running) if running else None
    return info


TAG_FIELDS = ("artist", "title", "album", "albumartist", "track", "tracktotal", "disc", "disctotal",
              "year", "genre", "label", "comp")


def read_tags(path: str) -> dict:
    """The tags a file has right now (what Curator would keep with "as-is")."""
    from mediafile import MediaFile
    out = {"file": os.path.basename(path), "error": ""}
    try:
        mf = MediaFile(path)
    except Exception as e:
        out["error"] = str(e) or type(e).__name__
        return out
    for f in TAG_FIELDS:
        out[f] = getattr(mf, f, None)
    out["length"] = mf.length or 0
    out["quality"] = f"{mf.format or ''} {round((mf.bitrate or 0) / 1000)} kb/s" + (
        f" {mf.bitdepth}-bit" if getattr(mf, "bitdepth", 0) else "") + (
        f" {round((mf.samplerate or 0) / 1000, 1)} kHz" if mf.samplerate else "")
    out["mb_trackid"] = mf.mb_trackid or ""
    out["mb_albumid"] = mf.mb_albumid or ""
    out["art"] = bool(mf.art)
    return out


@app.route("/review/<int:rid>/tags")
def review_tags(rid):
    r = db.one("SELECT * FROM reviews WHERE id=? AND kind='music'", rid)
    if not r:
        abort(404)
    paths = db.jload(r["data"]).get("paths", [])
    rows = [read_tags(p) if os.path.exists(p) else {"file": os.path.basename(p), "error": "no longer in the inbox"}
            for p in paths]
    return render_template("_tags.html", rows=rows)


SPLIT_V = 2  # bump when split_groups' rules change, so pending reviews are looked at again


@app.route("/review/<int:rid>")
def review(rid):
    r = db.one("SELECT * FROM reviews WHERE id=?", rid)
    if not r:
        abort(404)
    data = db.jload(r["data"])
    nxt = db.one("SELECT id FROM reviews WHERE status='pending' AND kind=? AND id>? ORDER BY id LIMIT 1", r["kind"], rid)
    tpl = "review_music.html" if r["kind"] == "music" else "review_book.html"
    waiting = _waiting_on(_review_jobs().get(rid))
    seeds = {}
    if r["kind"] == "book":
        from .books.pipeline import seed_from_candidate
        if data.get("split_v") != SPLIT_V and r["status"] == "pending":
            # Several books in one folder? Worked out once per version of the rules, on first view.
            from .books.probe import split_groups
            data["split"] = split_groups([f for f in data["unit"]["files"] if os.path.exists(f)])
            data["split_v"] = SPLIT_V
            db.run("UPDATE reviews SET data=? WHERE id=?", db.jdump(data), rid)
        seeds = {c["asin"]: seed_from_candidate(c, data.get("guess", {}).get("title", ""))
                 for c in data.get("candidates", [])}
    return render_template(tpl, r=r, d=data, busy=bool(waiting), waiting=waiting, next_id=nxt["id"] if nxt else None,
                           seeds=seeds,
                           running_ids=",".join(str(x["id"]) for x in db.q("SELECT id FROM jobs WHERE status='running'")))


def _mbid(s: str) -> str:
    s = s.strip().rstrip("/")
    return s.rsplit("/", 1)[-1] if "musicbrainz.org" in s else s


@app.post("/review/<int:rid>/music")
def review_music(rid):
    r = db.one("SELECT * FROM reviews WHERE id=? AND kind='music' AND status='pending'", rid)
    if not r:
        abort(404)
    action = request.form["action"]
    if action == "lookup":
        jobs.submit("music_lookup", f"Look up release for: {r['title']}",
                    {"review_id": rid, "mbid": _mbid(request.form["mbid"])}, priority=jobs.PRIORITY_USER)
        return redirect(url_for("review", rid=rid))
    if action == "search":
        jobs.submit("music_search", f"Search MusicBrainz: {request.form.get('artist', '')} - {request.form.get('album', '')}",
                    {"review_id": rid, "artist": request.form.get("artist", "").strip(),
                     "album": request.form.get("album", "").strip()}, dedupe=False, priority=jobs.PRIORITY_USER)
        return redirect(url_for("review", rid=rid))
    if action == "tracks":
        jobs.submit("music_tracks", f"Match tracks one by one: {r['title']}", {"review_id": rid},
                    priority=jobs.PRIORITY_USER)
        return redirect(url_for("review", rid=rid))
    if action == "dismiss":
        return _dismiss(rid)
    mbid = _mbid(request.form.get("mbid", ""))
    jobs.submit("music_review", f"Import reviewed: {r['title']}", {"review_id": rid, "action": action, "mbid": mbid},
                priority=jobs.PRIORITY_USER)
    return _next(r)


@app.post("/review/<int:rid>/book")
def review_book(rid):
    r = db.one("SELECT * FROM reviews WHERE id=? AND kind='book' AND status='pending'", rid)
    if not r:
        abort(404)
    data = db.jload(r["data"])
    action = request.form["action"]
    if action == "search":
        from .books.identify import SEARCH_FIELDS
        fields = {k: request.form.get(k, "").strip() for k in SEARCH_FIELDS}
        if not any(fields.values()):
            return redirect(url_for("review", rid=rid))
        label = ", ".join(v for v in fields.values() if v)
        jobs.submit("book_research", f"Search Audible: {label}"[:120], {"review_id": rid, **fields}, dedupe=False,
                    priority=jobs.PRIORITY_USER)
        return redirect(url_for("review", rid=rid))
    if action == "dismiss":
        return _dismiss(rid)
    if action == "split":
        return _split_book(r, data, request.form.get("how", "detected"))
    if action == "manual":
        from .books.pipeline import manual_meta
        keys = ("title", "author", "narrator", "series", "series_index", "year", "publisher", "summary",
                "cover_url", "asin", "author_image", "author_bio", "genres")
        manual = {k: request.form.get(k, "").strip() for k in keys}
        try:
            manual_meta(manual)
        except ValueError as e:
            data["manual_error"] = str(e)
            data["manual"] = manual
            db.run("UPDATE reviews SET data=? WHERE id=?", db.jdump(data), rid)
            return redirect(url_for("review", rid=rid) + "#manual")
        jobs.submit("book_one", f"Build book from your details: {manual['author']} - {manual['title']}",
                    {"unit": data["unit"], "mode": data["mode"], "drop": r["drop_path"], "manual": manual,
                     "review_id": rid}, priority=jobs.PRIORITY_USER)
        return _next(r)
    asin = request.form.get("asin", "").strip().upper()
    if not asin:
        abort(400)
    jobs.submit("book_one", f"Build reviewed book: {r['title']}",
                {"unit": data["unit"], "mode": data["mode"], "drop": r["drop_path"], "asin": asin, "review_id": rid},
                priority=jobs.PRIORITY_USER)
    return _next(r)


def _split_book(r, data, how: str):
    """Several books in one folder: one job per book, each identified on
    its own (it may come back as its own review). This review is closed."""
    files = data["unit"]["files"]
    groups = [g["files"] for g in data.get("split") or []] if how == "detected" else [[f] for f in files]
    if len(groups) < 2:
        abort(400)
    for g in groups:
        jobs.submit("book_one", f"Split book: {os.path.basename(g[0])}" + (f" (+{len(g) - 1} files)" if len(g) > 1 else ""),
                    {"unit": {"path": g[0], "files": g}, "mode": data["mode"], "drop": r["drop_path"]},
                    priority=jobs.PRIORITY_USER)
    now = time.time()
    db.run("UPDATE reviews SET status='resolved', updated=? WHERE id=?", now, r["id"])
    if data["mode"] == "legacy":  # the migration must not queue the whole folder again
        db.run("INSERT INTO drops(path,kind,sig,status,note,updated) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(path) DO UPDATE SET status=excluded.status, note=excluded.note, updated=excluded.updated",
               data["unit"]["path"], "legacy", "", "done", f"split into {len(groups)} books", now)
    db.event("books", f"Split {r['title']} into {len(groups)} books")
    return _next(r)


def _dismiss(rid):
    r = db.one("SELECT * FROM reviews WHERE id=?", rid)
    db.run("UPDATE reviews SET status='dismissed', updated=? WHERE id=?", time.time(), rid)
    if r["kind"] == "book":
        from .books import pipeline
        pipeline.dismiss(r)  # files to quarantine; the drop folder goes once nothing in it is waiting
        db.event("books", f"Dismissed {r['title']} (files in quarantine)")
    else:
        db.run("UPDATE drops SET status='stuck', note='review dismissed; files left in the inbox' WHERE path=?",
               r["drop_path"])
    return _next(r)


def _next(r):
    nxt = db.one("SELECT id FROM reviews WHERE status='pending' AND kind=? AND id>? ORDER BY id LIMIT 1", r["kind"], r["id"])
    return redirect(url_for("review", rid=nxt["id"]) if nxt else url_for("review_list"))


# --- duplicates -------------------------------------------------------------------

@app.route("/duplicates")
def duplicates():
    page = int(request.args.get("page", 1))
    rows = db.q("SELECT * FROM dupes WHERE status='open' ORDER BY artist, album LIMIT 200 OFFSET ?", (page - 1) * 200)
    total = db.one("SELECT COUNT(*) n FROM dupes WHERE status='open'")["n"]
    splits = db.q("SELECT * FROM splits WHERE status='open' ORDER BY artist, album")
    groups = [(r, db.jload(r["data"])) for r in rows]
    return render_template("duplicates.html", groups=groups, total=total, page=page, splits=splits,
                           scan=db.get("scan_summary"))


@app.post("/duplicates/scan")
def duplicates_scan():
    jobs.submit("music_scan", "Scan music library for duplicates")
    return redirect(url_for("duplicates"))


@app.post("/duplicates/resolve")
def duplicates_resolve():
    ids = [int(i) for i in request.form.getlist("id")]
    title = f"Quarantine {len(ids)} duplicate group(s)" if ids else "Quarantine all duplicates"
    jobs.submit("music_resolve_dupes", title, {"ids": ids}, dedupe=False)
    return redirect(url_for("duplicates"))


@app.post("/splits/<int:sid>/consolidate")
def split_consolidate(sid):
    jobs.submit("music_consolidate", f"Merge split album #{sid}", {"split_id": sid})
    return redirect(url_for("duplicates") + "#splits")


# --- quarantine ---------------------------------------------------------------------

@app.route("/quarantine")
def quarantine_page():
    page = int(request.args.get("page", 1))
    rows = db.q("SELECT * FROM quarantine WHERE status='held' ORDER BY id DESC LIMIT 200 OFFSET ?", (page - 1) * 200)
    total = db.one("SELECT COUNT(*) n FROM quarantine WHERE status='held'")["n"]
    return render_template("quarantine.html", rows=[(r, db.jload(r["meta"], {})) for r in rows], total=total,
                           page=page, days=cfg.quarantine_days)


@app.post("/quarantine/<int:qid>/restore")
def quarantine_restore(qid):
    r = db.one("SELECT kind FROM quarantine WHERE id=?", qid)
    try:
        dst = quarantine.restore(qid)
    except Exception as e:
        db.event("quarantine", f"Restore failed: {e}", "error")
        return redirect(url_for("quarantine_page"))
    if r["kind"] == "music" and dst.startswith(os.path.abspath(cfg.music_library)):
        jobs.submit("music_sync", "Sync library (restored file)")
        Plex().refresh_folders([os.path.dirname(dst)]) if Plex().enabled else None
    return redirect(url_for("quarantine_page"))


@app.post("/quarantine/<int:qid>/purge")
def quarantine_purge(qid):
    quarantine.purge(qid)
    return redirect(url_for("quarantine_page"))


# --- books ----------------------------------------------------------------------------

@app.route("/books")
def books():
    rows = db.q("SELECT * FROM books ORDER BY author, series, title")
    legacy_done = db.one("SELECT COUNT(*) n FROM drops WHERE kind='legacy' AND status='done'")["n"]
    return render_template("books.html", rows=rows, legacy=cfg.books_legacy, legacy_done=legacy_done)


@app.post("/books/migrate")
def books_migrate():
    jobs.submit("books_migrate", "Queue legacy audiobooks for migration", {"limit": request.form.get("limit", "")},
                dedupe=False)
    return redirect(url_for("jobs_page"))


@app.post("/books/recheck")
def books_recheck():
    jobs.submit("books_recheck", "Re-check lengths of pending book reviews", priority=jobs.PRIORITY_USER)
    return redirect(url_for("jobs_page"))


@app.post("/books/genres")
def books_genres():
    jobs.submit("books_genres", "Genres for every audiobook in the library", priority=jobs.PRIORITY_USER)
    return redirect(url_for("jobs_page"))


@app.post("/books/plex")
def books_plex():
    db.run("UPDATE books SET plex_done=0") if request.form.get("all") else None
    jobs.submit("books_plex", "Plex metadata for audiobooks")
    return redirect(url_for("jobs_page"))


# --- jobs / settings ------------------------------------------------------------------------

@app.route("/jobs")
def jobs_page():
    active, queued_total = active_jobs(200)
    done = db.q("SELECT * FROM jobs WHERE status NOT IN ('running','queued') ORDER BY finished DESC LIMIT 200")
    return render_template("jobs.html", active=active, queued_total=queued_total, done=done,
                           running_ids=",".join(str(j["id"]) for j in active if j["status"] == "running"))


@app.route("/jobs/<int:jid>")
def job_detail(jid):
    r = db.one("SELECT * FROM jobs WHERE id=?", jid)
    if not r:
        abort(404)
    return render_template("job.html", j=r, params=db.jload(r["params"], {}), result=db.jload(r["result"], {}))


@app.post("/jobs/<int:jid>/cancel")
def job_cancel(jid):
    jobs.cancel(jid)
    return redirect(request.referrer or url_for("jobs_page"))


@app.post("/jobs/cancel-queued")
def jobs_cancel_queued():
    db.run("UPDATE jobs SET status='cancelled', finished=? WHERE status='queued'", time.time())
    return redirect(url_for("jobs_page"))


@app.post("/run/<name>")
def run_task(name):
    titles = {"music_sync": "Sync music library", "music_artist_art": "Artist photos & bios",
              "books_plex": "Plex metadata for audiobooks", "purge": "Purge expired quarantine",
              "music_tracks_all": "Match all music reviews track by track"}
    if name not in titles:
        abort(404)
    jobs.submit(name, titles[name])
    return redirect(url_for("jobs_page"))


@app.route("/settings", methods=["GET", "POST"])
def settings():
    msg = ""
    if request.method == "POST":
        if request.form.get("action") == "book_workers":
            try:
                n = jobs.set_book_workers(int(request.form.get("book_workers", "")))
                db.put("book_workers", n)
                db.event("jobs", f"Audiobook workers set to {n}")
                msg = f"Audiobook workers: {n}. " + ("Extra workers start now." if n >= len(jobs._book_threads)
                                                     else "Extra workers stop after the book they're on.")
            except ValueError:
                msg = "Not changed: give a whole number."
        elif request.form.get("action") == "create_books_library":
            try:
                Plex().create_music_library(request.form.get("name") or "Audiobooks", cfg.books_library)
                msg = "Created the Plex library."
            except Exception as e:
                msg = f"Plex said: {e}"
        else:
            vals = {k: request.form.get(k, "").strip() for k in cfg.EDITABLE}
            try:
                cfg.apply_overrides(vals)
                db.put("settings", {k: getattr(cfg, k) for k in cfg.EDITABLE})
                _apply_beets_threshold()
                msg = "Saved."
            except ValueError as e:
                msg = f"Not saved: {e}"
    plex_libs, plex_err = [], ""
    try:
        plex_libs = [s for s in Plex().sections() if s.get("type") == "artist"] if Plex().enabled else []
    except Exception as e:
        plex_err = str(e)
    workers = {"target": jobs.book_workers(), "alive": len(jobs._book_threads), "max": jobs.MAX_BOOK_WORKERS,
               "busy": db.one("SELECT COUNT(*) n FROM jobs WHERE lane='books' AND status='running'")["n"],
               "queued": db.one("SELECT COUNT(*) n FROM jobs WHERE lane='books' AND status='queued'")["n"],
               "cpus": os.cpu_count() or 1}
    return render_template("settings.html", cfg=cfg, msg=msg, plex_libs=plex_libs, plex_err=plex_err, workers=workers,
                           books_lib=Plex().section_for(cfg.books_library) if plex_libs else None)


def _apply_beets_threshold():
    try:
        from beets import config
        config["match"]["strong_rec_thresh"].set(cfg.music_auto_distance)
    except Exception:
        pass
