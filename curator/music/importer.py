"""Importing music drops from the inbox.

Each top-level folder in the music inbox is a "drop". beets splits it into
albums (by folder and tags) and looks each one up on MusicBrainz, using
AcoustID fingerprints when fpcalc is available. Strong matches are tagged,
renamed and moved into the library straight away. Loose files that don't
add up to a release are then matched one track at a time (tracks.py); what
is still left waits in the review queue with its candidates.
"""

from __future__ import annotations

import logging
import os
import shutil
import time

from beets.dbcore.query import AndQuery, MatchQuery
from beets.importer import Action, ImportSession
from beets.util import bytestring_path

from .. import db, fsutil, quarantine
from ..config import cfg
from . import beetsenv, dedupe

log = logging.getLogger("curator.music")


def _hooks():
    """The plugin module as beets loaded it (beetsplug.curatorhooks)."""
    import sys
    return sys.modules.get("beetsplug.curatorhooks")


def _paths(task) -> list[str]:
    return sorted(os.fsdecode(i.path) for i in task.items)


def _candidate(m, with_tracks: bool) -> dict:
    info = m.info
    c = {
        "id": info.album_id, "album": info.album, "artist": info.artist, "year": info.year,
        "country": info.country, "label": info.label, "media": info.media, "mediums": info.mediums,
        "albumtype": info.albumtype, "catalognum": info.catalognum, "disambig": info.albumdisambig,
        "tracks": len(info.tracks or []), "missing": len(m.extra_tracks), "unmatched": len(m.extra_items),
        "distance": round(float(m.distance), 4), "score": round(100 * (1 - float(m.distance))),
        "url": f"https://musicbrainz.org/release/{info.album_id}" if info.album_id else "",
    }
    if with_tracks:
        c["mapping"] = [
            {"file": os.path.basename(os.fsdecode(it.path)), "track": t.index, "title": t.title,
             "artist": t.artist or info.artist}
            for it, t in sorted(m.mapping.items(), key=lambda p: (p[1].medium or 0, p[1].medium_index or p[1].index or 0))
        ]
        c["missing_titles"] = [t.title for t in m.extra_tracks][:30]
        c["unmatched_files"] = [os.path.basename(os.fsdecode(i.path)) for i in m.extra_items]
    return c


class CuratorSession(ImportSession):
    """Non-interactive session. ``target`` limits it to one reviewed album."""

    def __init__(self, lib, paths, drop: str, target: dict | None = None):
        super().__init__(lib, None, [bytestring_path(p) for p in paths], None)
        self.drop = drop
        self.target = target  # {"paths": [...], "action": "apply"|"asis", "mbid": "..."}
        self.queued_reviews = 0
        self.applied = 0
        self.loose: list[dict] = []  # failed groups to try track by track before reviewing

    def should_resume(self, path) -> bool:
        return False

    def choose_item(self, task):
        return Action.ASIS if self.target and self.target["action"] == "asis" else Action.SKIP

    def choose_match(self, task):
        paths = _paths(task)
        if self.target is not None:
            if not set(paths) & set(self.target["paths"]):
                return Action.SKIP
            if self.target["action"] == "asis":
                self.applied += 1
                return Action.ASIS
            for m in task.candidates or []:
                if m.info.album_id == self.target["mbid"]:
                    self.applied += 1
                    return m
            if self.target.get("soft"):
                return Action.SKIP
            raise RuntimeError("MusicBrainz did not return the chosen release for these files")

        cands = list(task.candidates or [])
        best = cands[0] if cands else None
        if best is not None and float(best.distance) <= cfg.music_auto_distance and int(task.rec or 0) >= 3:
            self.applied += 1
            return best

        if best is None:
            reason = "No MusicBrainz match"
        else:
            reason = f"Best match is {round(100 * (1 - float(best.distance)))}% similar"
            if len(cands) > 1 and float(cands[1].distance) - float(best.distance) < 0.05:
                reason += "; several releases fit about as well"
        src = task.source
        data = {
            "paths": paths,
            "current": {"artist": src.artist, "album": src.name, "files": len(paths)},
            "candidates": [_candidate(m, i < 3) for i, m in enumerate(cands[:8])],
        }
        artist = src.artist or "Unknown artist"
        if len({i.albumartist or i.artist for i in task.items}) > 1:
            artist = "Various Artists"
        title = f"{artist} - {src.name or os.path.basename(self.drop)}"
        from .tracks import group_is_loose
        if group_is_loose(len(paths), data["candidates"][0]["score"] if data["candidates"] else None):
            self.loose.append({"paths": paths, "title": title, "reason": reason, "data": data})
            return Action.SKIP
        _upsert_review(self.drop, paths, title, reason, data)
        self.queued_reviews += 1
        return Action.SKIP


def _upsert_review(drop: str, paths: list[str], title: str, reason: str, data: dict) -> None:
    now = time.time()
    for r in db.q("SELECT id, data FROM reviews WHERE kind='music' AND status='pending' AND drop_path=?", drop):
        if set(db.jload(r["data"])["paths"]) & set(paths):
            db.run("UPDATE reviews SET title=?, reason=?, data=?, updated=? WHERE id=?",
                   title, reason, db.jdump(data), now, r["id"])
            return
    db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('music',?,?,?,?,?,?)",
           drop, title, reason, db.jdump(data), now, now)


def _post_import(lib) -> list[str]:
    """Dedupe what was just imported; return folders to refresh in Plex."""
    hooks = _hooks()
    album_ids = set(hooks.IMPORTED_ALBUMS) if hooks else set()
    item_ids = set(hooks.IMPORTED_ITEMS) if hooks else set()
    if hooks:
        hooks.IMPORTED_ALBUMS.clear()
        hooks.IMPORTED_ITEMS.clear()
    folders: set[str] = set()
    pool = []
    for aid in album_ids:
        a = lib.get_album(aid)
        if a is None:
            continue
        folders.update(os.path.dirname(os.fsdecode(i.path)) for i in a.items())
        if a.mb_albumid:
            pool.extend(lib.items(MatchQuery("mb_albumid", a.mb_albumid)))
        else:
            pool.extend(lib.items(AndQuery([MatchQuery("albumartist", a.albumartist), MatchQuery("album", a.album)])))
    for iid in item_ids:
        it = lib.get_item(iid)
        if it is not None:
            folders.add(os.path.dirname(os.fsdecode(it.path)))
    uniq = {i.id: i for i in pool}
    removed = 0
    for g in dedupe.find_groups(uniq.values()):
        folders.update(dedupe.resolve(lib, g, reason="duplicate (import)"))
        removed += len(g) - 1
    if removed:
        db.event("music", f"Quarantined {removed} lower-quality duplicate(s) after import")
    dedupe.merge_album_rows(lib, album_ids)
    return sorted(folders)


def _audio_left(path: str) -> int:
    if os.path.isfile(path):
        return 1 if beetsenv.is_audio(path) else 0
    n = 0
    for _, _, files in os.walk(path):
        n += sum(1 for f in files if beetsenv.is_audio(f))
    return n


def finish_drop(drop: str) -> str:
    """Set the drop's status; remove it once nothing importable is left."""
    pending = db.one("SELECT COUNT(*) n FROM reviews WHERE kind='music' AND status='pending' AND drop_path=?", drop)["n"]
    left = _audio_left(drop) if os.path.exists(drop) else 0
    if pending:
        status, note = "review", f"{pending} album(s) waiting for review"
    elif left:
        status, note = "stuck", f"{left} file(s) could not be imported"
    else:
        status, note = "done", ""
        if os.path.exists(drop):
            if _only_empty_dirs(drop):
                shutil.rmtree(drop, ignore_errors=True)
            else:
                quarantine.hold("music", drop, "import leftovers (non-audio files)")
    db.run("UPDATE drops SET status=?, note=?, sig=?, updated=? WHERE path=?", status, note,
           fsutil.current_sig(drop), time.time(), drop)
    return status


def pre_dedupe(drop: str) -> int:
    """Duplicates inside the drop itself (e.g. 'Song.mp3' + 'Song (1).mp3')
    would otherwise show up as unmatched files and force a review."""
    from beets import library
    items = []
    for d, _, files in os.walk(drop):
        for f in files:
            if beetsenv.is_audio(f):
                try:
                    items.append(library.Item.from_path(bytestring_path(os.path.join(d, f))))
                except Exception:
                    pass
    n = 0
    for g in dedupe.find_groups(items):
        winner = os.fsdecode(g[0].path)
        for it in g[1:]:
            quarantine.hold("music", os.fsdecode(it.path), "duplicate inside an inbox drop", winner=winner,
                            meta={"title": it.title, "quality": dedupe.quality.from_item(it).label(),
                                  "winner_quality": dedupe.quality.from_item(g[0]).label()})
            n += 1
        p = os.fsdecode(g[0].path)
        clean = dedupe.quality.clean_name(p)
        if clean != p and not os.path.exists(clean):
            os.rename(p, clean)
    return n


def _status(ctx):
    hooks = _hooks()
    if hooks is not None:
        hooks.STATUS = (lambda m: ctx.step(m)) if ctx else None


def import_drop(drop: str, ctx=None) -> dict:
    lib = beetsenv.setup()
    _status(ctx)
    if ctx:
        ctx.step("Checking the drop for duplicate files")
    if os.path.isdir(drop):
        n = pre_dedupe(drop)
        if n:
            db.event("music", f"{os.path.basename(drop)}: set aside {n} duplicate file(s) inside the drop")
    beetsenv.set_search_ids([])
    beetsenv.set_import_mode(autotag=True, move=True, copy=False, write=True)
    if ctx:
        ctx.progress(0.05, "Matching against MusicBrainz", force=True)
    s = CuratorSession(lib, [drop], drop)
    s.run()
    singles = _loose_pass(lib, drop, s, ctx)
    if ctx:
        ctx.step("Checking the library for duplicates of what was imported")
    folders = _post_import(lib)
    status = finish_drop(drop)
    db.event("music", f"Imported {s.applied} album(s)"
             + (f" and {singles} track(s) matched one by one" if singles else "")
             + f" from {os.path.basename(drop)}"
             + (f", {s.queued_reviews} need review" if s.queued_reviews else ""))
    return {"applied": s.applied, "tracks": singles, "review": s.queued_reviews, "status": status,
            "folders": folders}


def _loose_pass(lib, drop: str, s: CuratorSession, ctx=None) -> int:
    """Match the groups that didn't fit a release one track at a time;
    queue a review for whatever is still left."""
    from . import tracks
    paths = [p for g in s.loose for p in g["paths"]]
    if not paths:
        return 0
    if ctx:
        ctx.step(f"{len(paths)} file(s) didn't fit a whole album; matching them track by track")
    res = tracks.import_tracks(lib, drop, paths, ctx, 0.5, 0.45)
    left = set(res["left"])
    for g in s.loose:
        rest = [p for p in g["paths"] if p in left]
        if not rest:
            continue
        g["data"]["paths"] = rest
        g["data"]["current"]["files"] = len(rest)
        g["data"]["tracks_tried"] = True
        _upsert_review(drop, rest, g["title"], g["reason"] + "; no confident match track by track either",
                       g["data"])
        s.queued_reviews += 1
    return len(res["imported"])


def tracks_review(review_id: int, ctx=None) -> dict:
    """"Match tracks one by one" on a review: import what can be identified,
    keep the review for the rest."""
    from . import tracks
    r = db.one("SELECT * FROM reviews WHERE id=? AND kind='music'", review_id)
    if not r or r["status"] != "pending":
        raise ValueError("review not pending")
    data = db.jload(r["data"])
    paths = [p for p in data["paths"] if os.path.exists(p)]
    if not paths:
        db.run("UPDATE reviews SET status='dismissed', updated=? WHERE id=?", time.time(), review_id)
        raise ValueError("the files are no longer in the inbox")
    lib = beetsenv.setup()
    _status(ctx)
    beetsenv.set_import_mode(autotag=True, move=True, copy=False, write=True)
    res = tracks.import_tracks(lib, r["drop_path"], paths, ctx, 0.05, 0.85)
    now = time.time()
    if not res["left"]:
        db.run("UPDATE reviews SET status='resolved', updated=? WHERE id=?", now, review_id)
    else:
        data["paths"] = res["left"]
        data["current"]["files"] = len(res["left"])
        data["tracks_tried"] = True
        reason = r["reason"]
        if res["imported"]:
            reason = (f"{len(res['imported'])} track(s) matched one by one; "
                      f"these {len(res['left'])} weren't identified")
        db.run("UPDATE reviews SET reason=?, data=?, updated=? WHERE id=?", reason, db.jdump(data), now, review_id)
    if ctx:
        ctx.step("Checking the library for duplicates of what was imported")
    folders = _post_import(lib)
    finish_drop(r["drop_path"])
    if res["imported"]:
        db.event("music", f"{r['title']}: {len(res['imported'])} track(s) matched one by one"
                 + (f", {len(res['left'])} still need you" if res["left"] else ""))
    return {"imported": len(res["imported"]), "left": len(res["left"]), "folders": folders}


def apply_review(review_id: int, action: str, mbid: str = "", ctx=None) -> dict:
    r = db.one("SELECT * FROM reviews WHERE id=? AND kind='music'", review_id)
    if not r or r["status"] != "pending":
        raise ValueError("review not pending")
    data = db.jload(r["data"])
    paths = [p for p in data["paths"] if os.path.exists(p)]
    if not paths:
        db.run("UPDATE reviews SET status='dismissed', updated=? WHERE id=?", time.time(), review_id)
        raise ValueError("the files are no longer in the inbox")
    lib = beetsenv.setup()
    _status(ctx)
    beetsenv.set_search_ids([mbid] if action == "apply" else [])
    # autotag stays on even for "as-is": only then does beets ask
    # choose_match, which is what limits the import to this one album.
    beetsenv.set_import_mode(autotag=True, move=True, copy=False, write=True)
    try:
        if ctx:
            ctx.progress(0.1, "Tagging and moving files", force=True)
        s = CuratorSession(lib, [r["drop_path"]], r["drop_path"],
                           target={"paths": paths, "action": action, "mbid": mbid})
        s.run()
    finally:
        beetsenv.set_search_ids([])
        beetsenv.set_import_mode(autotag=True)
    if not s.applied:
        raise RuntimeError("nothing was imported (were the files changed?)")
    db.run("UPDATE reviews SET status='resolved', updated=? WHERE id=?", time.time(), review_id)
    folders = _post_import(lib)
    finish_drop(r["drop_path"])
    db.event("music", f"Imported reviewed album: {r['title']}")
    return {"folders": folders}


def recheck_review(review_id: int, mbid: str) -> dict:
    """Look up a release the user pasted, to show it as a candidate."""
    r = db.one("SELECT * FROM reviews WHERE id=?", review_id)
    data = db.jload(r["data"])
    beetsenv.setup()
    from beets import library
    from beets.autotag.match import tag_album
    from beets.autotag.source import Source
    items = [library.Item.from_path(bytestring_path(p)) for p in data["paths"] if os.path.exists(p)]
    proposal = tag_album(Source.from_items(items), search_ids=[mbid])
    cands = [_candidate(m, True) for m in proposal.candidates]
    if not cands:
        raise ValueError("MusicBrainz has no release with that id")
    known = {c["id"] for c in data["candidates"]}
    data["candidates"] = [c for c in cands if c["id"] not in known] + data["candidates"]
    db.run("UPDATE reviews SET data=?, updated=? WHERE id=?", db.jdump(data), time.time(), review_id)
    return cands[0]


def _only_empty_dirs(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    for _, _, files in os.walk(path):
        if files:
            return False
    return True


def search_review(review_id: int, artist: str, album: str) -> dict:
    """MusicBrainz text search with the artist/album the user typed."""
    r = db.one("SELECT * FROM reviews WHERE id=?", review_id)
    data = db.jload(r["data"])
    beetsenv.setup()
    from beets import library
    from beets.autotag.match import tag_album
    from beets.autotag.source import Source
    items = [library.Item.from_path(bytestring_path(p)) for p in data["paths"] if os.path.exists(p)]
    if not items:
        raise ValueError("the files are no longer in the inbox")
    src = Source.from_items(items)
    proposal = tag_album(src, search_artist=artist or src.artist, search_name=album or src.name)
    cands = [_candidate(m, i < 5) for i, m in enumerate(proposal.candidates[:10])]
    data["candidates"] = cands
    data["search"] = {"artist": artist, "album": album}
    db.run("UPDATE reviews SET data=?, updated=? WHERE id=?", db.jdump(data), time.time(), review_id)
    return {"candidates": len(cands)}
