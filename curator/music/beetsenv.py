"""Configure beets as a library (no CLI) and open its database."""

from __future__ import annotations

import os
import shutil
import threading

from ..config import cfg

_lock = threading.Lock()
_lib = None

AUDIO_EXT = {".mp3", ".flac", ".m4a", ".mp4", ".aac", ".ogg", ".oga", ".opus", ".wma", ".wav",
             ".aif", ".aiff", ".ape", ".wv", ".alac", ".mpc", ".dsf"}

PATH_FORMAT = "$albumartist/$album/${pic_disc}$track ${pic_artist}$title"


def beets_config() -> dict:
    data = os.path.join(cfg.data_dir, "beets")
    plugins = ["musicbrainz", "fetchart", "embedart", "curatorhooks"]
    if shutil.which("fpcalc"):
        plugins.append("chroma")
    if cfg.lyrics:
        plugins.append("lyrics")
    if cfg.replaygain and shutil.which("ffmpeg"):
        plugins.append("replaygain")
    c = {
        "directory": cfg.music_library,
        "library": os.path.join(data, "library.db"),
        "statefile": os.path.join(data, "state.pickle"),
        "pluginpath": [os.path.join(os.path.dirname(os.path.dirname(__file__)), "beetsplug_ext")],
        "plugins": plugins,
        "threaded": True,
        "art_filename": "cover",
        "va_name": "Various Artists",
        "per_disc_numbering": True,  # Picard numbers tracks per disc: 2-01, 2-02...
        "paths": {"default": PATH_FORMAT, "comp": PATH_FORMAT, "singleton": "$artist/$title"},
        "import": {
            "write": True, "copy": False, "move": True, "resume": False, "incremental": False,
            # One folder = one album (CD1/CD2 subfolders are joined). Splitting
            # folders by artist+album tags broke compilations without an album
            # artist into one "album" per artist; mixed folders of singles are
            # handled track by track instead (tracks.py).
            "quiet": True, "timid": False, "duplicate_action": "keep", "group_albums": False,
            "log": os.path.join(data, "import.log"), "languages": ["en"], "detail": False,
        },
        "match": {
            "strong_rec_thresh": cfg.music_auto_distance,
            # Partial albums are imported as-is, so missing tracks alone must
            # not force a review.
            "max_rec": {"missing_tracks": "strong", "unmatched_tracks": "medium"},
            "distance_weights": {"missing_tracks": 0.3},
        },
        # With more than one metadata source loaded (MusicBrainz + AcoustID),
        # beets penalises every file whose source is unknown, which turns
        # perfect matches into reviews. Both sources are MusicBrainz data.
        "musicbrainz": {"searchlimit": 8, "extra_tags": ["year", "catalognum", "label", "media"],
                        "data_source_mismatch_penalty": 0.0},
        "fetchart": {"auto": True, "minwidth": 300, "maxwidth": 1400, "enforce_ratio": "2%",
                     "sources": ["filesystem", "coverart", "itunes", "amazon", "albumart"]},
        "embedart": {"auto": True, "maxwidth": 1000, "remove_art_file": False},
        "lyrics": {"auto": True, "synced": True, "sources": ["lrclib"], "force": False},
        "replaygain": {"auto": True, "backend": "ffmpeg", "overwrite": False, "threads": 2},
        "chroma": {"auto": True, "data_source_mismatch_penalty": 0.0},
    }
    if cfg.acoustid_api_key:
        c["acoustid"] = {"apikey": cfg.acoustid_api_key}
    return c


def setup():
    """Load config + plugins once and return the shared Library."""
    global _lib
    with _lock:
        if _lib is not None:
            return _lib
        import beets
        from beets import config, library, plugins

        os.makedirs(os.path.join(cfg.data_dir, "beets"), exist_ok=True)
        config.read(user=False, defaults=True)
        config.set(beets_config())
        plugins.load_plugins()
        _lib = library.Library(config["library"].as_filename(), config["directory"].as_filename())
        plugins.send("library_opened", lib=_lib)
        return _lib


def set_search_ids(ids: list[str]) -> None:
    from beets import config
    config["import"]["search_ids"].set(list(ids))


def set_import_mode(**kw) -> None:
    from beets import config
    for k, v in kw.items():
        config["import"][k].set(v)


def is_audio(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in AUDIO_EXT
