"""Track-by-track matching, for files that don't add up to a release.

Loose singles, a couple of tracks from an album, or a folder of mixed songs
never match a whole MusicBrainz release well. Like Picard's per-file lookup,
each file is identified on its own (AcoustID fingerprint first, then its
artist/title tags), and then filed under the best release that contains that
exact recording: the album its tags name if MusicBrainz has it, otherwise the
earliest official studio album, then EP, then single. Compilations are only a
last resort, so a song doesn't end up under "Various Artists".

The files are then imported as a partial album of that release, so they get
the usual Artist/Album/NN Title layout, cover art, lyrics and ReplayGain.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import unicodedata

from beets.util import bytestring_path

from ..config import cfg

log = logging.getLogger("curator.music")

TAG_ONLY_DISTANCE = 0.12  # without a fingerprint, the tags must agree closely
PREFERRED_COUNTRIES = ("XW", "US", "GB", "CA", "XE")
TYPE_ORDER = {"album": 0, "ep": 1, "single": 2}

_release_cache: dict[tuple[str, str], dict | None] = {}


def _chroma():
    return sys.modules.get("beetsplug.chroma")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[\(\[].*?(remaster|deluxe|edition|version|expanded|anniversary).*?[\)\]]", " ", s)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def same_title(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    return bool(a) and a == b


def identify(path: str) -> dict | None:
    """Which recording is this file? None when nothing is trustworthy."""
    from beets import library
    from beets.autotag.match import tag_item
    from beets.autotag.source import Source

    item = library.Item.from_path(bytestring_path(path))
    chroma = _chroma()
    fp_recordings: list[str] = []
    if chroma is not None:
        if item.path not in chroma._matches:
            chroma.acoustid_match(log, item.path)
        fp_recordings = list(chroma._matches.get(item.path, ([], []))[0])

    proposal = tag_item(Source.from_items([item]))
    cands = list(proposal.candidates)
    by_fp = [m for m in cands if m.info.track_id in fp_recordings]
    if by_fp:
        # The fingerprint says which recording it is, whatever the tags say.
        best, how = by_fp[0], "fingerprint"
    elif cands and float(cands[0].distance) <= TAG_ONLY_DISTANCE:
        best, how = cands[0], "tags"
    else:
        return None
    return {
        "path": path, "recording": best.info.track_id, "title": best.info.title,
        "artist": best.info.artist, "distance": round(float(best.distance), 4), "how": how,
        "album_hint": item.album or "", "artist_hint": item.albumartist or item.artist or "",
    }


def _rank(rel: dict, album_hint: str) -> tuple:
    rg = rel.get("release_group") or {}
    primary = (rg.get("primary_type") or "").lower()
    secondary = [s.lower() for s in rg.get("secondary_types") or []]
    compilation = "compilation" in secondary
    named = bool(album_hint) and same_title(rel.get("title", ""), album_hint) and not compilation
    return (
        0 if named else 1,                                   # the album its tags name
        0 if (rel.get("status") or "").lower() == "official" else 1,
        1 if compilation else 0,
        0 if not secondary else 1,                           # studio, not live/remix/soundtrack...
        TYPE_ORDER.get(primary, 3),
        (rel.get("date") or "9999")[:10],                    # earliest release
        0 if rel.get("country") in PREFERRED_COUNTRIES else 1,
    )


def pick_release(recording_id: str, album_hint: str = "") -> dict | None:
    """The release to file this recording under."""
    key = (recording_id, _norm(album_hint))
    if key in _release_cache:
        return _release_cache[key]
    from beets.metadata_plugins import get_metadata_source
    mb = get_metadata_source("musicbrainz")
    out = None
    if mb is not None:
        try:
            rec = mb.mb_api.get_recording(recording_id, includes=["releases", "release-groups"])
        except Exception as e:
            log.warning("MusicBrainz recording %s: %s", recording_id, e)
            rec = None
        releases = [r for r in (rec or {}).get("releases") or []
                    if (r.get("status") or "").lower() != "pseudo-release"]
        if releases:
            best = min(releases, key=lambda r: _rank(r, album_hint))
            rg = best.get("release_group") or {}
            out = {"id": best["id"], "title": best.get("title", ""), "date": best.get("date", ""),
                   "type": rg.get("primary_type") or "", "secondary": rg.get("secondary_types") or []}
    _release_cache[key] = out
    return out


def plan(paths: list[str], ctx=None, start: float = 0.0, span: float = 1.0) -> dict:
    """Identify each file and choose its release.

    Returns {"releases": {release id: {"title", "paths": [...]}}, "unmatched": [...]}.
    """
    releases: dict[str, dict] = {}
    unmatched: list[str] = []
    for n, p in enumerate(paths):
        if ctx:
            ctx.progress(start + span * n / max(1, len(paths)),
                         f"Matching track {n + 1} of {len(paths)} on its own: {os.path.basename(p)}")
        try:
            hit = identify(p)
            rel = pick_release(hit["recording"], hit["album_hint"]) if hit else None
        except Exception as e:
            if type(e).__name__ == "Cancelled":
                raise
            log.warning("track match failed for %s: %s", p, e)
            hit = rel = None
        if not rel:
            unmatched.append(p)
            continue
        releases.setdefault(rel["id"], {"title": rel["title"], "paths": []})["paths"].append(p)
    return {"releases": releases, "unmatched": unmatched}


def import_tracks(lib, drop: str, paths: list[str], ctx=None, start: float = 0.0, span: float = 1.0) -> dict:
    """Match ``paths`` one by one and import the ones that were identified.

    Returns {"imported": [paths], "left": [paths], "releases": n}.
    """
    from . import beetsenv
    from .importer import CuratorSession

    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return {"imported": [], "left": [], "releases": 0}
    p = plan(paths, ctx, start, span * 0.6)
    done = 0
    for rid, rel in p["releases"].items():
        if ctx:
            ctx.progress(start + span * (0.6 + 0.4 * done / max(1, len(p["releases"]))),
                         f"Tagging {len(rel['paths'])} track(s) as part of \"{rel['title']}\"", force=True)
        beetsenv.set_search_ids([rid])
        try:
            # Each file is its own one-track task: a file only ever gets the
            # release chosen for it, even if its folder-mates went elsewhere.
            s = CuratorSession(lib, rel["paths"], drop,
                               target={"paths": rel["paths"], "action": "apply", "mbid": rid, "soft": True})
            s.run()
        finally:
            beetsenv.set_search_ids([])
        done += 1
    imported = [x for x in paths if not os.path.exists(x)]
    left = [x for x in paths if os.path.exists(x)]
    return {"imported": imported, "left": left, "releases": len(p["releases"])}


def group_is_loose(n_files: int, best_score: int | None) -> bool:
    """Should a group that didn't match a release be tried track by track?
    Small groups always; bigger ones only when no release came close (a
    near miss on a real album is better decided in the review queue)."""
    return n_files <= cfg.music_loose_max or best_score is None or best_score < 75
