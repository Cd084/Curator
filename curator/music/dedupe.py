"""Duplicate tracks: the same recording on the same release.

Different recordings of a song are never touched, and a recording that is
also on a compilation is not a duplicate of the album copy. Two files are
duplicates when they are the same track of the same release:

1. same MusicBrainz release-track id, or
2. same release id + recording id, or
3. (untagged) same album artist + album + disc + track + title, and lengths
   within 3 s of each other.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from collections import defaultdict

from beets.dbcore.query import MatchQuery

from .. import db, quality, quarantine

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_QUOTES = dict.fromkeys(map(ord, "‘’‛′´`"), "'") | dict.fromkeys(
    map(ord, "“”„″"), '"')


def norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKC", s or "").translate(_DASHES).translate(_QUOTES).casefold()
    return re.sub(r"[^\w]+", "", s)


def mb_key(item) -> tuple | None:
    if item.mb_albumid and item.mb_trackid:
        return ("rec", item.mb_albumid, item.mb_trackid)
    if item.mb_releasetrackid:
        return ("rt", item.mb_releasetrackid)
    return None


def tag_key(item) -> tuple:
    return ("tag", norm(item.albumartist or item.artist), norm(item.album), item.disc or 1,
            item.track or 0, norm(item.title))


def track_key(item) -> tuple:
    return mb_key(item) or tag_key(item)


def find_groups(items) -> list[list]:
    """Groups of duplicate items (each group has 2+), best first.

    Files are joined when they share a MusicBrainz key, or when their tags
    agree (album artist, album, disc, track, title) and their lengths are
    within 3 s, unless both carry different MusicBrainz ids. That catches an
    untagged MP3 sitting next to a Picard-tagged FLAC of the same track."""
    items = [i for i in items if i.title or i.mb_trackid]
    parent = list(range(len(items)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[find(a)] = find(b)

    by_mb: dict[tuple, list[int]] = defaultdict(list)
    by_tag: dict[tuple, list[int]] = defaultdict(list)
    mbk = [mb_key(i) for i in items]
    for n, it in enumerate(items):
        if mbk[n]:
            by_mb[mbk[n]].append(n)
        if it.title:
            by_tag[tag_key(it)].append(n)
    for idx in by_mb.values():
        for n in idx[1:]:
            union(idx[0], n)
    for idx in by_tag.values():
        for a_pos, a in enumerate(idx):
            for b in idx[a_pos + 1:]:
                if abs((items[a].length or 0) - (items[b].length or 0)) > 3:
                    continue
                if mbk[a] and mbk[b] and mbk[a] != mbk[b]:
                    continue
                union(a, b)
    comps: dict[int, list[int]] = defaultdict(list)
    for n in range(len(items)):
        comps[find(n)].append(n)
    groups = []
    for idx in comps.values():
        if len(idx) < 2:
            continue
        if len({mbk[n] for n in idx if mbk[n]}) > 1:
            continue  # an untagged file bridged two different releases: leave it alone
        g = [items[n] for n in idx]
        order = quality.rank([quality.from_item(i) for i in g])
        groups.append([g[i] for i in order])
    return groups


def describe(group) -> dict:
    best = group[0]
    return {
        "album": best.album, "artist": best.albumartist or best.artist, "title": best.title,
        "items": [{"id": i.id, "path": os.fsdecode(i.path), "quality": quality.from_item(i).label(),
                   "length": round(i.length or 0, 1)} for i in group],
    }


def resolve(lib, group, reason: str = "duplicate") -> list[str]:
    """Quarantine all but the best item. Returns folders touched."""
    winner, losers = group[0], group[1:]
    wpath = os.fsdecode(winner.path)
    touched = {os.path.dirname(wpath)}
    for it in losers:
        p = os.fsdecode(it.path)
        if os.path.exists(p):
            quarantine.hold("music", p, reason, winner=wpath, meta={
                "artist": it.artist, "album": it.album, "title": it.title,
                "quality": quality.from_item(it).label(), "winner_quality": quality.from_item(winner).label()})
        touched.add(os.path.dirname(p))
        album = it.get_album()
        it.remove(delete=False, with_album=False)
        if album is not None and not list(album.items()):
            album.remove(delete=False, with_items=False)
    tidy_name(winner)
    return sorted(touched)


def tidy_name(item) -> None:
    """'05 Song (1).mp3' -> '05 Song.mp3' once the original name is free."""
    p = os.fsdecode(item.path)
    clean = quality.clean_name(p)
    if clean != p and not os.path.exists(clean):
        os.rename(p, clean)
        item.path = os.fsencode(clean)
        item.store()


def merge_album_rows(lib, album_ids: set[int]) -> None:
    """After an import of a release that was already in the library, beets
    has two Album rows for it. Fold the newer into the older."""
    by_rel: dict[str, list] = defaultdict(list)
    for aid in album_ids:
        a = lib.get_album(aid)
        if a is not None and a.mb_albumid:
            by_rel[a.mb_albumid].append(a)
    for rel in by_rel:
        rows = sorted(lib.albums(MatchQuery("mb_albumid", rel)), key=lambda a: a.id)
        if len(rows) < 2:
            continue
        keep = rows[0]
        for other in rows[1:]:
            for it in other.items():
                it.album_id = keep.id
                it.store()
            other.remove(delete=False, with_items=False)


def scan_library(lib, ctx=None) -> dict:
    """Rebuild the duplicate and split-folder reports."""
    items = list(lib.items())
    if ctx:
        ctx.progress(0.3, f"Grouping {len(items):,} tracks")
    groups = find_groups(items)
    now = time.time()
    with db.tx() as c:
        c.execute("DELETE FROM dupes WHERE status='open'")
        for g in groups:
            d = describe(g)
            c.execute("INSERT INTO dupes(album,artist,key,data,created) VALUES(?,?,?,?,?)",
                      (d["album"], d["artist"], repr(track_key(g[0])), db.jdump(d), now))
    if ctx:
        ctx.progress(0.7, "Looking for albums split across folders")
    folders: dict[str, set] = defaultdict(set)
    names: dict[str, tuple] = {}
    for it in items:
        if it.mb_albumid:
            folders[it.mb_albumid].add(os.path.dirname(os.fsdecode(it.path)))
            names[it.mb_albumid] = (it.album, it.albumartist)
    splits = {k: v for k, v in folders.items() if len(v) > 1}
    with db.tx() as c:
        c.execute("DELETE FROM splits WHERE status='open'")
        for rel, dirs in splits.items():
            c.execute("INSERT INTO splits(album_id,album,artist,folders,created) VALUES(?,?,?,?,?)",
                      (rel, names[rel][0], names[rel][1], db.jdump(sorted(dirs)), now))
    extra = sum(len(g) - 1 for g in groups)
    untagged = sum(1 for it in items if not it.mb_albumid)
    db.put("scan_summary", {"at": now, "tracks": len(items), "groups": len(groups), "extra": extra,
                            "splits": len(splits), "untagged": untagged})
    return {"tracks": len(items), "duplicate_groups": len(groups), "extra_files": extra,
            "split_albums": len(splits), "untagged": untagged}


def resolve_report(lib, dupe_ids: list[int] | None = None, ctx=None) -> dict:
    """Quarantine the losers of reported groups (all open ones by default)."""
    if dupe_ids:
        rows = [db.one("SELECT * FROM dupes WHERE id=? AND status='open'", i) for i in dupe_ids]
        rows = [r for r in rows if r]
    else:
        rows = db.q("SELECT * FROM dupes WHERE status='open'")
    moved, folders = 0, set()
    for n, r in enumerate(rows):
        d = db.jload(r["data"])
        items = [lib.get_item(x["id"]) for x in d["items"]]
        items = [i for i in items if i is not None and os.path.exists(os.fsdecode(i.path))]
        if len(items) > 1:
            # Re-rank with current data rather than trusting the report.
            order = quality.rank([quality.from_item(i) for i in items])
            group = [items[i] for i in order]
            folders.update(resolve(lib, group))
            moved += len(group) - 1
        db.run("UPDATE dupes SET status='resolved' WHERE id=?", r["id"])
        if ctx:
            ctx.progress((n + 1) / max(1, len(rows)), f"{moved} duplicates quarantined")
    if moved:
        db.event("music", f"Quarantined {moved} duplicate tracks")
    return {"quarantined": moved, "folders": sorted(folders)}


def consolidate_split(lib, split_id: int) -> list[str]:
    """Move every track of a split release into the one folder beets wants."""
    r = db.one("SELECT * FROM splits WHERE id=?", split_id)
    if not r:
        return []
    touched = set(db.jload(r["folders"]))
    albums = list(lib.albums(MatchQuery("mb_albumid", r["album_id"])))
    if len(albums) > 1:
        merge_album_rows(lib, {a.id for a in albums})
        albums = list(lib.albums(MatchQuery("mb_albumid", r["album_id"])))
    for a in albums:
        for it in a.items():
            it.move()
            touched.add(os.path.dirname(os.fsdecode(it.path)))
        a.move()
    for f in list(touched):
        quarantine.prune_empty(f, lib_root(lib))
    db.run("UPDATE splits SET status='resolved' WHERE id=?", split_id)
    return sorted(touched)


def lib_root(lib) -> str:
    return os.fsdecode(lib.directory)
