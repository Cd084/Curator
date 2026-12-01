"""Keep the beets catalogue in step with what is on disk.

The first run adopts the existing library as-is: tags are read, nothing is
written, moved or renamed. Later runs pick up files added or removed outside
Curator and re-read files whose modification time changed."""

from __future__ import annotations

import os
from collections import defaultdict

from beets import library
from beets.dbcore.query import MatchQuery
from beets.util import bytestring_path

from .. import db
from .beetsenv import is_audio


def _walk(root: str):
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif is_audio(e.name):
                        yield e.path, e.stat().st_mtime
        except OSError:
            continue


def sync(lib, ctx=None) -> dict:
    root = os.fsdecode(lib.directory)
    if ctx:
        ctx.progress(0.01, "Listing files", force=True)
    on_disk: dict[str, float] = {}
    for n, (p, m) in enumerate(_walk(root)):
        on_disk[p] = m
        if ctx and n % 2000 == 0:
            ctx.progress(0.02, f"Listing files: {n:,}")
    known = {os.fsdecode(i.path): i for i in lib.items()}

    removed = 0
    for p, it in known.items():
        if p not in on_disk:
            album = it.get_album()
            it.remove(delete=False, with_album=False)
            if album is not None and not list(album.items()):
                album.remove(delete=False, with_items=False)
            removed += 1

    changed = 0
    for p, it in known.items():
        if p in on_disk and on_disk[p] > (it.mtime or 0) + 1:
            try:
                it.read()
                it.mtime = on_disk[p]
                it.store()
                changed += 1
            except Exception as e:
                db.event("music", f"Could not re-read {p}: {e}", "warn")

    new = [p for p in on_disk if p not in known]
    by_dir: dict[str, list[str]] = defaultdict(list)
    for p in new:
        by_dir[os.path.dirname(p)].append(p)
    added, failed, done = 0, 0, 0
    for d, paths in by_dir.items():
        groups: dict[tuple, list] = defaultdict(list)
        for p in sorted(paths):
            try:
                it = library.Item.from_path(bytestring_path(p))
            except Exception as e:
                failed += 1
                db.event("music", f"Unreadable file {p}: {e}", "warn")
                continue
            groups[(it.mb_albumid or "", it.albumartist or it.artist, it.album)].append(it)
        for items in groups.values():
            existing = None
            if items[0].mb_albumid:
                existing = next(iter(lib.albums(MatchQuery("mb_albumid", items[0].mb_albumid))), None)
            with lib.transaction():
                if existing is not None:
                    for it in items:
                        it.album_id = existing.id
                        lib.add(it)
                elif items[0].album:
                    lib.add_album(items)
                else:
                    for it in items:
                        lib.add(it)
            added += len(items)
        done += len(paths)
        if ctx:
            ctx.progress(0.05 + 0.95 * done / max(1, len(new)), f"Reading tags: {done:,} / {len(new):,} new files")
    db.put("library_synced", {"files": len(on_disk), "added": added, "removed": removed, "changed": changed})
    return {"files": len(on_disk), "added": added, "removed": removed, "changed": changed, "unreadable": failed}
