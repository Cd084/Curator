"""beets plugin loaded by Curator.

* Picard-style path fields so new imports sit next to existing files:
  ``Artist/Album/[disc-]NN [Track Artist - ]Title``
* Records what each import added, so Curator can dedupe and refresh Plex.
"""

from __future__ import annotations

from beets.plugins import BeetsPlugin

IMPORTED_ALBUMS: list[int] = []
STATUS = None  # set by Curator to a callable(str) while an import runs
IMPORTED_ITEMS: list[int] = []


def _disc(item) -> str:
    total = item.disctotal or 0
    if total > 1 and item.disc:
        return (f"{item.disc:02d}" if total > 9 else str(item.disc)) + "-"
    return ""


def _track_artist(item) -> str:
    """Picard's ~multiartist: prefix the track artist when the album has
    tracks by more than one artist (or a track artist differs)."""
    album = item.get_album() if item.album_id else None
    if album is None:
        return ""
    artists = {i.artist for i in album.items()}
    if len(artists) > 1 or (item.artist and item.artist != album.albumartist):
        return f"{item.artist} - " if item.artist else ""
    return ""


def _say(msg: str) -> None:
    if STATUS:
        try:
            STATUS(msg)
        except Exception:
            pass


def _loaded() -> set[str]:
    from beets import plugins
    return {type(p).__module__.rsplit(".", 1)[-1] for p in plugins.find_plugins()}


class CuratorHooks(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.template_fields["pic_disc"] = _disc
        self.template_fields["pic_artist"] = _track_artist
        self.register_listener("album_imported", self._album)
        self.register_listener("import_task_start", self._start)
        self.register_listener("import_task_apply", self._apply)
        self.register_listener("import_task_files", self._files)
        self.register_listener("item_imported", self._item)

    def _album(self, lib, album):
        IMPORTED_ALBUMS.append(album.id)
        _say(f"Imported {album.albumartist} - {album.album}")

    def _start(self, session, task):
        try:
            src = task.source
            what = f"{src.artist or '?'} - {src.name or '?'}"
        except Exception:
            what = f"{len(task.items)} file(s)"
        _say(f"MusicBrainz lookup: {what}" + (" (with audio fingerprints)" if "chroma" in _loaded() else ""))

    def _apply(self, session, task):
        extras = [n for n, p in (("cover art", "fetchart"), ("lyrics", "lyrics"), ("ReplayGain", "replaygain"))
                  if p in _loaded()]
        _say("Match chosen: tagging" + (", fetching " + ", ".join(extras) if extras else ""))

    def _files(self, session, task):
        _say(f"Moving {len(task.items)} file(s) into the library")

    def _item(self, lib, item):
        IMPORTED_ITEMS.append(item.id)
