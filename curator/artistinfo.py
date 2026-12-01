"""Photos and bios for Plex artists that have none.

Music artists: MusicBrainz id -> Wikidata image (Wikimedia Commons) and the
English Wikipedia summary; fanart.tv artist thumbs when FANART_API_KEY is
set. Audiobook authors: Audnexus (Audible) first, then Open Library.
Only missing pieces are filled, and what Curator sets is locked so Plex
doesn't replace it."""

from __future__ import annotations

import logging
import re
import time
import urllib.parse

import requests

from .config import cfg

log = logging.getLogger("curator.artistinfo")
_s = requests.Session()
_last_mb = 0.0


def _get(url: str, **params):
    _s.headers["User-Agent"] = cfg.user_agent
    r = _s.get(url, params=params, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def _mb(path: str, **params):
    global _last_mb
    wait = 1.1 - (time.time() - _last_mb)
    if wait > 0:
        time.sleep(wait)
    _last_mb = time.time()
    return _get(f"https://musicbrainz.org/ws/2/{path}", fmt="json", **params)


def mbid_for(artist: dict, lib=None) -> str | None:
    for g in artist.get("Guid", []):
        if g.get("id", "").startswith("mbid://"):
            return g["id"][7:]
    name = artist.get("title", "")
    if lib is not None:
        from beets.dbcore.query import MatchQuery
        for it in lib.items(MatchQuery("albumartist", name)):
            if it.mb_albumartistid and it.albumartist == name:
                return it.mb_albumartistid.split(";")[0]
    res = _mb("artist", query=f'artist:"{name}"', limit=3) or {}
    for a in res.get("artists", []):
        if a.get("score", 0) >= 95 and a.get("name", "").casefold() == name.casefold():
            return a["id"]
    return None


def wikidata_info(mbid: str) -> dict:
    out: dict = {}
    data = _mb(f"artist/{mbid}", inc="url-rels") or {}
    qid = None
    for rel in data.get("relations", []):
        url = rel.get("url", {}).get("resource", "")
        if rel.get("type") == "wikidata":
            qid = url.rstrip("/").rsplit("/", 1)[-1]
    if not qid:
        return out
    ent = (_get("https://www.wikidata.org/wiki/Special:EntityData/%s.json" % qid) or {}).get("entities", {}).get(qid, {})
    p18 = ent.get("claims", {}).get("P18", [])
    if p18:
        fname = p18[0]["mainsnak"]["datavalue"]["value"]
        out["image"] = ("https://commons.wikimedia.org/wiki/Special:FilePath/"
                        + urllib.parse.quote(fname.replace(" ", "_")) + "?width=1000")
    title = ent.get("sitelinks", {}).get("enwiki", {}).get("title")
    if title:
        s = _get("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title.replace(" ", "_")))
        if s and s.get("extract"):
            out["bio"] = s["extract"]
    return out


def fanart_thumb(mbid: str) -> str | None:
    if not cfg.fanart_api_key:
        return None
    d = _get(f"https://webservice.fanart.tv/v3/music/{mbid}", api_key=cfg.fanart_api_key) or {}
    thumbs = sorted(d.get("artistthumb", []), key=lambda t: int(t.get("likes", 0)), reverse=True)
    return thumbs[0]["url"] if thumbs else None


def music_artist_info(artist: dict, lib=None) -> dict:
    mbid = mbid_for(artist, lib)
    if not mbid:
        return {}
    info = wikidata_info(mbid)
    f = fanart_thumb(mbid)
    if f:
        info["image"] = f
    return info


def openlibrary_author(name: str) -> dict:
    d = _get("https://openlibrary.org/search/authors.json", q=name, limit=3) or {}
    for doc in d.get("docs", []):
        if doc.get("name", "").casefold() != name.casefold():
            continue
        key = doc["key"]
        out = {"image": f"https://covers.openlibrary.org/a/olid/{key}-L.jpg?default=false"}
        a = _get(f"https://openlibrary.org/authors/{key}.json") or {}
        bio = a.get("bio")
        if isinstance(bio, dict):
            bio = bio.get("value")
        if bio:
            out["bio"] = re.sub(r"\s+\n", "\n", bio).strip()
        try:
            if requests.head(out["image"], timeout=15, allow_redirects=True).status_code != 200:
                out.pop("image")
        except requests.RequestException:
            out.pop("image")
        return out
    return {}


def apply_to_plex(plex, section_key: str, artist: dict, info: dict, force: bool = False) -> list[str]:
    """Set missing (or, with force, all) of image/bio on a Plex artist."""
    done = []
    rk = artist["ratingKey"]
    if info.get("image") and (force or not artist.get("thumb")):
        plex.set_poster_url(rk, info["image"])
        plex.edit(rk, 8, section_key, thumb_locked=True)
        done.append("photo")
    if info.get("bio") and (force or not artist.get("summary")):
        plex.edit(rk, 8, section_key, summary=info["bio"])
        done.append("bio")
    return done


def fill_music_artists(plex, section_key: str, lib=None, names: list[str] | None = None, ctx=None) -> dict:
    artists = plex.artists_missing_art(section_key)
    if names is not None:
        wanted = {n.casefold() for n in names}
        artists = [a for a in artists if a.get("title", "").casefold() in wanted]
    skipped = {s.casefold() for s in (_skip_list() or [])}
    artists = [a for a in artists if a.get("title", "").casefold() not in skipped]
    photos = bios = 0
    for n, a in enumerate(artists):
        if ctx:
            ctx.progress(n / max(1, len(artists)), f"{a.get('title')} ({n + 1}/{len(artists)})")
        try:
            done = apply_to_plex(plex, section_key, a, music_artist_info(a, lib))
        except Exception as e:
            log.warning("artist %s: %s", a.get("title"), e)
            continue
        photos += "photo" in done
        bios += "bio" in done
        if not done:
            _remember_skip(a.get("title", ""))
    return {"checked": len(artists), "photos": photos, "bios": bios}


def _skip_list() -> list[str]:
    from . import db
    return db.get("artistinfo_nothing_found", [])


def _remember_skip(name: str) -> None:
    """Don't look the same artist up every night when nothing exists."""
    from . import db
    s = db.get("artistinfo_nothing_found", [])
    if name and name not in s:
        s.append(name)
        db.put("artistinfo_nothing_found", s[-20000:])
