"""Find books in a folder tree and read what the files say about themselves."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field

import mutagen

log = logging.getLogger("curator.books")

AUDIO = {".mp3", ".m4b", ".m4a", ".mp4", ".aac", ".flac", ".ogg", ".opus", ".wma", ".wav"}
DISC_DIR = re.compile(r"^(cd|disc|disk|part|teil|volume|vol)[\s._-]*\d+\b.*$", re.I)


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.casefold() for t in re.split(r"(\d+)", s)]


def _audio_files(d: str) -> list[str]:
    try:
        return sorted((os.path.join(d, f) for f in os.listdir(d)
                       if os.path.splitext(f)[1].lower() in AUDIO and not f.startswith(".")), key=natural_key)
    except OSError:
        return []


def _subdirs(d: str) -> list[str]:
    try:
        return sorted((os.path.join(d, f) for f in os.listdir(d)
                       if os.path.isdir(os.path.join(d, f)) and not f.startswith(".")), key=natural_key)
    except OSError:
        return []


def find_books(root: str, drop: bool = False) -> list[dict]:
    """Book units under root: {"path": folder-or-file, "files": [...]}.

    A folder with audio files is a book (CD1/CD2-style subfolders are folded
    into it). Loose audio files directly in a library root are one book each
    when they are .m4b/.m4a, otherwise they are grouped by their album tag.

    With drop=True root is one inbox drop: its own files are one book (125
    part-files of one m4b set included) unless split_groups sees several
    books in them, e.g. "07. Hunters of Dune.m4b" + "08. Sandworms of Dune.m4b"."""
    out: list[dict] = []

    def visit(d: str, top: bool):
        files = _audio_files(d)
        subs = _subdirs(d)
        disc_subs = [s for s in subs if DISC_DIR.match(os.path.basename(s)) and _audio_files(s)]
        if top and drop:
            groups = split_groups(files)
            if groups:
                out.extend({"path": g["files"][0], "files": g["files"]} for g in groups)
                disc_subs = []
            elif files or disc_subs:
                all_files = list(files)
                for s in disc_subs:
                    all_files += _audio_files(s)
                out.append({"path": d, "files": all_files})
            for s in subs:
                if s not in disc_subs:
                    visit(s, False)
            return
        if top:
            loose: dict[str, list[str]] = {}
            for f in files:
                if f.lower().endswith((".m4b", ".m4a")):
                    out.append({"path": f, "files": [f]})
                else:
                    loose.setdefault(_tag(f, "album") or os.path.splitext(os.path.basename(f))[0], []).append(f)
            for album, fs in loose.items():
                out.append({"path": fs[0], "files": fs, "loose_album": album})
            for s in subs:
                visit(s, False)
            return
        if files or disc_subs:
            all_files = list(files)
            for s in disc_subs:
                all_files += _audio_files(s)
            out.append({"path": d, "files": all_files})
            for s in subs:
                if s not in disc_subs:
                    visit(s, False)
            return
        for s in subs:
            visit(s, False)

    visit(root, True)
    return out


# "Disc 2", "Part 03", "CD1", "(1 of 6)", "Chapter 7"...: parts of one book, not separate books.
_PART = re.compile(r"[\s._,:;(\[-]*(?:\b(?:disc|disk|cd|part|pt|volume|vol|teil|chapter|chap|track)\.?\s*\d+"
                   r"|\b\d+\s*of\s*\d+\b)[)\]]?.*$", re.I)


def _norm_album(s: str) -> str:
    s = _PART.sub("", s or "")
    return re.sub(r"[^\w]+", " ", s).strip().casefold()


def _norm_name(path: str) -> str:
    s = os.path.splitext(os.path.basename(path))[0]
    s = re.sub(r"^\s*\d+\s*[-._)]*\s*", "", s)   # leading track number: "07. Hunters of Dune"
    s = _PART.sub("", s)
    s = re.sub(r"[\s._-]+\d+$", "", s)            # trailing number: "Book_01"
    return re.sub(r"[^\w]+", " ", s).strip().casefold()


def split_groups(files: list[str]) -> list[dict]:
    """If a folder's files look like several books, the groups:
    [{"label": ..., "files": [...]}], else []. Uses album tags when every
    file has one (parts like "Disc 2" don't count as different), otherwise
    file names, but only for whole-book files (.m4b/.m4a): chapter files are
    often named after their chapter, which would look like many books."""
    if len(files) < 2:
        return []
    albums = [_tag(f, "album") for f in files]
    if all(albums):
        keys = [_norm_album(a) for a in albums]
        labels = albums
        if len(set(keys)) < 2 and _whole_books(files):
            # One album tag for a whole series ("The New Dune Chronicles"):
            # long .m4b files with different titles are still different books.
            titles = [_tag(f, "title") for f in files]
            if all(titles):
                keys = [_norm_album(t) for t in titles]
                labels = titles
    else:
        keys = [_norm_name(f) for f in files]
        labels = [os.path.splitext(os.path.basename(f))[0] for f in files]
        if len(set(keys)) == len(files) and not all(f.lower().endswith((".m4b", ".m4a")) for f in files):
            return []
    if len(set(keys)) < 2 or not all(keys):
        return []
    groups: dict[str, dict] = {}
    for f, k, label in zip(files, keys, labels):
        groups.setdefault(k, {"label": _PART.sub("", label).strip(" -_.,") or label, "files": []})["files"].append(f)
    return list(groups.values())


WHOLE_BOOK_MIN = 60 * 60  # a single file this long is a book, not a chapter or part


def _whole_books(files: list[str]) -> bool:
    """Every file is an .m4b/.m4a of at least an hour."""
    if not all(f.lower().endswith((".m4b", ".m4a")) for f in files):
        return False
    for f in files:
        try:
            m = mutagen.File(f)
            if not m or float(m.info.length or 0) < WHOLE_BOOK_MIN:
                return False
        except Exception:
            return False
    return True


def _tag(path: str, key: str) -> str:
    try:
        f = mutagen.File(path, easy=True)
        v = f.get(key) if f and f.tags else None
        return str(v[0]) if v else ""
    except Exception:
        return ""


@dataclass
class FileInfo:
    path: str
    duration: float = 0.0
    bitrate: int = 0  # bits/s
    codec: str = ""
    channels: int = 2
    sample_rate: int = 44100
    tags: dict = field(default_factory=dict)
    chapters: list = field(default_factory=list)  # [(start_s, title)]
    has_cover: bool = False


def ffprobe_duration(path: str) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=120).stdout.strip()
        return float(out or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def _mp3_length(f, path: str) -> float:
    """MP3 length from mutagen, unless it disagrees with size / bitrate.
    Files split or joined by some tools keep a LAME/Xing header with the
    frame count of a different (shorter) file, and mutagen trusts it: a
    74 min file reads as 3 min. Then ask ffprobe."""
    length = float(f.info.length or 0)
    br = int(getattr(f.info, "bitrate", 0) or 0)
    if not br:
        return length
    size = os.path.getsize(path) - int(getattr(f.tags, "size", 0) or 0)  # minus the ID3v2 block (cover art)
    est = size * 8 / br
    if est > 0 and abs(length - est) / est > 0.05:
        real = ffprobe_duration(path)
        if real > 0:
            log.info("%s: header says %.0fs, file is %.0fs", path, length, real)
            return real
    return length


def file_info(path: str) -> FileInfo:
    fi = FileInfo(path)
    try:
        f = mutagen.File(path)
    except Exception:
        f = None
    if f is None:
        return fi
    info = f.info
    fi.duration = float(getattr(info, "length", 0) or 0)
    fi.bitrate = int(getattr(info, "bitrate", 0) or 0)
    fi.channels = int(getattr(info, "channels", 2) or 2)
    fi.sample_rate = int(getattr(info, "sample_rate", 44100) or 44100)
    cname = type(f).__name__
    if cname in ("MP4",):
        fi.codec = getattr(info, "codec", "") or "mp4a"
        fi.codec = "aac" if fi.codec.startswith("mp4a") else fi.codec
        try:
            chs = getattr(f, "chapters", None)
            if chs:
                fi.chapters = [(c.start, c.title) for c in chs]
        except Exception:
            pass
        fi.has_cover = bool(f.tags and f.tags.get("covr"))
    elif cname in ("MP3", "EasyMP3"):
        fi.codec = "mp3"
        fi.duration = _mp3_length(f, path)
        fi.has_cover = bool(f.tags and any(k.startswith("APIC") for k in f.tags.keys()))
    else:
        fi.codec = cname.lower()
    try:
        e = mutagen.File(path, easy=True)
        if e is not None and e.tags:
            for k in ("album", "artist", "albumartist", "composer", "title", "genre", "date", "tracknumber",
                      "discnumber", "comment", "asin"):
                v = e.tags.get(k)
                if v:
                    fi.tags[k] = str(v[0])
    except Exception:
        pass
    return fi


def order_files(infos: list[FileInfo]) -> list[FileInfo]:
    """Disc/track tag order when every file has a distinct one, else names."""
    def num(s: str) -> int:
        m = re.match(r"\d+", s or "")
        return int(m.group()) if m else -1
    keys = [(num(i.tags.get("discnumber", "1")), num(i.tags.get("tracknumber", ""))) for i in infos]
    if all(k[1] >= 0 for k in keys) and len(set(keys)) == len(keys):
        return [i for _, i in sorted(zip(keys, infos), key=lambda p: p[0])]
    return sorted(infos, key=lambda i: natural_key(os.path.relpath(i.path, os.path.dirname(infos[0].path))))


def cover_file(folder: str) -> str | None:
    if not os.path.isdir(folder):
        return None
    for f in sorted(os.listdir(folder)):
        if f.lower() in ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png"):
            return os.path.join(folder, f)
    for f in sorted(os.listdir(folder)):
        if f.lower().endswith((".jpg", ".jpeg", ".png")):
            return os.path.join(folder, f)
    return None


def embedded_cover(path: str) -> bytes | None:
    """Cover picture stored inside an audio file (MP3 APIC, MP4 covr, FLAC)."""
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    tags = f.tags or {}
    try:
        if "covr" in tags and tags["covr"]:
            return bytes(tags["covr"][0])
        for k in list(tags.keys()):
            if str(k).startswith("APIC"):
                return tags[k].data
        pics = getattr(f, "pictures", None)
        if pics:
            return pics[0].data
    except Exception:
        return None
    return None
