"""The few Plex calls Curator needs: find libraries, scan a folder, wait for
the scan, and set artist/album posters and summaries."""

from __future__ import annotations

import logging
import os
import time
import urllib.parse

import requests

from .config import cfg

log = logging.getLogger("curator.plex")


class Plex:
    def __init__(self, url: str | None = None, token: str | None = None):
        self.url = (url or cfg.plex_url).rstrip("/")
        self.token = token or cfg.plex_token
        self.s = requests.Session()
        self.s.headers.update({"X-Plex-Token": self.token, "Accept": "application/json",
                               "X-Plex-Client-Identifier": "curator", "X-Plex-Product": "Curator"})

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.token)

    def _get(self, path: str, **params):
        r = self.s.get(self.url + path, params=params, timeout=60)
        r.raise_for_status()
        return r.json().get("MediaContainer", {}) if r.content else {}

    def sections(self) -> list[dict]:
        return self._get("/library/sections").get("Directory", [])

    def section_for(self, path: str) -> dict | None:
        """The library whose location contains path."""
        path = os.path.abspath(path)
        best = None
        for s in self.sections():
            for loc in s.get("Location", []):
                lp = os.path.abspath(loc["path"])
                if path == lp or path.startswith(lp.rstrip("/\\") + os.sep) or lp.startswith(path.rstrip("/\\") + os.sep):
                    if best is None or len(lp) > len(best[1]):
                        best = (s, lp)
        return best[0] if best else None

    def refresh(self, section_key: str, folder: str) -> None:
        self.s.get(f"{self.url}/library/sections/{section_key}/refresh", params={"path": folder}, timeout=60)

    def refresh_folders(self, folders: list[str]) -> int:
        """Partial scans for each folder (falls back to its parent if gone)."""
        if not self.enabled:
            return 0
        n = 0
        for f in sorted(set(folders)):
            while f and not os.path.isdir(f):
                f = os.path.dirname(f)
            sec = self.section_for(f) if f else None
            if sec:
                self.refresh(sec["key"], f)
                n += 1
        return n

    def wait_scan(self, section_key: str, timeout: float = 600) -> None:
        end = time.time() + timeout
        time.sleep(3)
        while time.time() < end:
            secs = {s["key"]: s for s in self.sections()}
            if not secs.get(str(section_key), {}).get("refreshing"):
                return
            time.sleep(5)

    def find(self, section_key: str, type_: int, title: str) -> list[dict]:
        return self._get(f"/library/sections/{section_key}/all", type=type_, title=title).get("Metadata", [])

    def album_by_folder(self, section_key: str, folder: str, title: str) -> dict | None:
        """The album (type 9) whose tracks live in folder."""
        folder = os.path.abspath(folder)
        for a in self.find(section_key, 9, title):
            tracks = self._get(f"/library/metadata/{a['ratingKey']}/children").get("Metadata", [])
            for t in tracks[:1]:
                f = t["Media"][0]["Part"][0]["file"]
                if os.path.abspath(os.path.dirname(f)) == folder:
                    return a
        return None

    def metadata(self, rating_key: str) -> dict:
        md = self._get(f"/library/metadata/{rating_key}", includeGuids=1).get("Metadata", [])
        return md[0] if md else {}

    def set_poster_url(self, rating_key: str, image_url: str) -> None:
        r = self.s.post(f"{self.url}/library/metadata/{rating_key}/posters",
                        params={"url": image_url}, timeout=120)
        r.raise_for_status()

    def edit(self, rating_key: str, type_: int, section_key: str, **fields) -> None:
        """fields like summary='...' (value set and locked), thumb_locked=True."""
        params = {"type": type_, "id": rating_key}
        for k, v in fields.items():
            if k.endswith("_locked"):
                params[f"{k[:-7]}.locked"] = 1 if v else 0
            else:
                params[f"{k}.value"] = v
                params[f"{k}.locked"] = 1
        r = self.s.put(f"{self.url}/library/sections/{section_key}/all", params=params, timeout=60)
        r.raise_for_status()

    def set_tags(self, rating_key: str, type_: int, section_key: str, field: str, values: list[str]) -> None:
        """Replace a tag list (field='genre', 'mood', ...) and lock it so a
        refresh doesn't put Plex's own back."""
        md = self.metadata(rating_key)
        have = [t.get("tag", "") for t in md.get(field.capitalize(), [])]
        params = {"type": type_, "id": rating_key, f"{field}.locked": 1}
        for i, v in enumerate(values):
            params[f"{field}[{i}].tag.tag"] = v
        drop = [h for h in have if h not in values]
        if drop:
            params[f"{field}[].tag.tag-"] = ",".join(urllib.parse.quote(h) for h in drop)
        r = self.s.put(f"{self.url}/library/sections/{section_key}/all", params=params, timeout=60)
        r.raise_for_status()

    def create_music_library(self, name: str, location: str, audiobooks: bool = True) -> None:
        """A Music-type library set up for audiobooks: local tags win, track
        progress is remembered, and music-only extras are off."""
        params = [("name", name), ("type", "artist"), ("agent", "tv.plex.agents.music"),
                  ("scanner", "Plex Music"), ("language", "en-US"), ("location", location)]
        if audiobooks:
            for k, v in {"respectTags": 1, "enableTrackOffsets": 1, "artistBios": 0, "albumReviews": 0,
                         "popularTracks": 0, "useExternalLyrics": 0, "concerts": 0, "musicAnalysis": 0}.items():
                params.append((f"prefs[{k}]", v))
        r = self.s.post(f"{self.url}/library/sections?{urllib.parse.urlencode(params)}", timeout=60)
        r.raise_for_status()

    def artists_missing_art(self, section_key: str) -> list[dict]:
        arts = self._get(f"/library/sections/{section_key}/all", type=8, includeGuids=1).get("Metadata", [])
        return [a for a in arts if not a.get("thumb") or not a.get("summary")]
