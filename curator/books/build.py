"""Build one chaptered, tagged .m4b per book with ffmpeg + mutagen."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import uuid

import requests
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from ..config import cfg
from .probe import FileInfo

BITRATES = [32, 48, 64, 96, 128]
GENERIC = re.compile(r"^\W*(?:chapter|track|part|kapitel|chapitre)?\W*\d+\W*$", re.I)


def safe(name: str, maxlen: int = 150) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".")
    name = re.sub(r"\s+", " ", name)
    return (name[:maxlen].rstrip() or "Unknown")


def target_paths(meta: dict) -> tuple[str, str]:
    folder = os.path.join(cfg.books_library, safe(meta["author"]), safe(meta["title"]))
    return folder, os.path.join(folder, safe(meta["title"]) + ".m4b")


def choose_chapters(infos: list[FileInfo], audible_chapters: dict | None) -> list[tuple[float, str]]:
    """Named chapters already in a single file > Audible's chapters when our
    length is within 1.5% of Audible's (scaled to fit) > numbered chapters
    already in the file > one chapter per file."""
    total = sum(i.duration for i in infos)
    embedded = []
    if len(infos) == 1 and len(infos[0].chapters) >= 2:
        embedded = [(s, t or f"Chapter {n + 1}") for n, (s, t) in enumerate(infos[0].chapters)]
        if not all(GENERIC.match(t or "1") for _, t in infos[0].chapters):
            return embedded
    aud = audible_chapters or {}
    if aud.get("chapters") and aud.get("runtime") and total:
        if abs(aud["runtime"] - total) / total < 0.015:
            k = total / aud["runtime"]
            return [(c["start"] * k, c["title"]) for c in aud["chapters"]]
    if embedded:
        return embedded
    if len(infos) > 1:
        titles = [i.tags.get("title", "").strip() for i in infos]
        meaningful = len(set(titles)) == len(titles) and all(titles)
        out, t = [], 0.0
        for n, i in enumerate(infos):
            out.append((t, titles[n] if meaningful else f"Part {n + 1:02d}"))
            t += i.duration
        return out
    return []


def _ffmeta(chapters: list[tuple[float, str]], total: float) -> str:
    lines = [";FFMETADATA1"]
    for n, (start, title) in enumerate(chapters):
        end = chapters[n + 1][0] if n + 1 < len(chapters) else total
        if end <= start:
            continue
        title = title.replace("\\", "\\\\").replace("=", "\\=").replace(";", "\\;").replace("#", "\\#").replace("\n", " ")
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start * 1000)}", f"END={int(end * 1000)}",
                  f"title={title}"]
    return "\n".join(lines) + "\n"


def encode_plan(infos: list[FileInfo]) -> dict:
    total = sum(i.duration for i in infos) or 1
    src_kbps = sum(i.bitrate * i.duration for i in infos) / total / 1000
    mono = all(i.channels == 1 for i in infos)
    can_copy = (all(i.codec == "aac" for i in infos)
                and len({(i.sample_rate, i.channels) for i in infos}) == 1)
    kbps = next((b for b in BITRATES if b >= src_kbps * 0.95), BITRATES[-1])
    if mono:
        kbps = min(kbps, 64)
    return {"copy": can_copy, "kbps": kbps, "mono": mono, "src_kbps": round(src_kbps)}


def build(infos: list[FileInfo], meta: dict, chapters: list[tuple[float, str]], progress=None) -> str:
    """Write the book into BOOKS_LIBRARY; returns the .m4b path."""
    folder, final = target_paths(meta)
    tmpdir = os.path.join(cfg.books_library, ".curator-tmp")
    os.makedirs(tmpdir, exist_ok=True)
    total = sum(i.duration for i in infos)
    need = sum(os.path.getsize(i.path) for i in infos) * 1.2
    if shutil.disk_usage(cfg.books_library).free < need + 2e9:
        raise RuntimeError("not enough free space on the audiobook disk")
    plan = encode_plan(infos)
    out = os.path.join(tmpdir, f"{uuid.uuid4().hex}.m4b")
    with tempfile.TemporaryDirectory() as td:
        lst = os.path.join(td, "list.txt")
        with open(lst, "w", encoding="utf-8") as f:
            for i in infos:
                f.write("file '" + i.path.replace("'", "'\\''") + "'\n")
        metaf = os.path.join(td, "meta.txt")
        with open(metaf, "w", encoding="utf-8") as f:
            f.write(_ffmeta(chapters, total))
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", lst,
               "-i", metaf, "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        if plan["copy"]:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", f"{plan['kbps']}k"] + (["-ac", "1"] if plan["mono"] else [])
        cmd += ["-movflags", "+faststart", "-f", "mp4", "-progress", "pipe:1", "-nostats", out]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        err_tail: list[str] = []
        import threading

        def drain():
            for line in p.stderr:
                err_tail.append(line)
                del err_tail[:-30]
        th = threading.Thread(target=drain, daemon=True)
        th.start()
        codecs = "/".join(sorted({i.codec.upper() for i in infos}))
        what = "Copying audio (no re-encode)" if plan["copy"] else f"Encoding audio ({codecs} to AAC {plan['kbps']} kb/s)"
        if progress:
            progress(0.0, what)
        speed, done_s = 0.0, 0.0
        for line in p.stdout:
            if line.startswith("speed="):
                try:
                    speed = float(line.split("=")[1].strip().rstrip("x") or 0)
                except ValueError:
                    pass
            elif line.startswith("out_time_us=") and total:
                try:
                    done_s = int(line.split("=")[1]) / 1e6
                except ValueError:
                    continue
            elif line.startswith("progress=") and progress and total:
                f = min(1.0, done_s / total)
                msg = f"{what}: {round(f * 100)}%"
                if speed > 0:
                    msg += f" · {speed:g}x speed · about {_dur((total - done_s) / speed)} left"
                progress(f, msg)
        p.wait()
        th.join(5)
        if p.returncode != 0:
            if os.path.exists(out):
                os.remove(out)
            raise RuntimeError("ffmpeg failed: " + "".join(err_tail)[-800:])
    if progress:
        progress(1.0, "Writing tags, chapters and cover")
    tag(out, meta)
    if progress:
        progress(1.0, "Moving into the library")
    os.makedirs(folder, exist_ok=True)
    if meta.get("cover_bytes"):
        with open(os.path.join(folder, "cover.jpg"), "wb") as f:
            f.write(meta["cover_bytes"])
    os.replace(out, final) if _same_fs(out, final) else shutil.move(out, final)
    return final


def _dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec >= 3600:
        return f"{sec // 3600} h {sec % 3600 // 60} min"
    if sec >= 60:
        return f"{sec // 60} min"
    return f"{sec} s"


def _same_fs(a: str, b: str) -> bool:
    try:
        return os.stat(os.path.dirname(a)).st_dev == os.stat(os.path.dirname(b)).st_dev
    except OSError:
        return False


def fetch_cover(url: str) -> bytes | None:
    if not url:
        return None
    # Ask Amazon for the full-size image rather than a thumbnail.
    url = re.sub(r"\._[^.]+_\.(jpg|png)$", r".\1", url)
    try:
        r = requests.get(url, timeout=30)
        if r.ok and r.headers.get("content-type", "").startswith("image/"):
            return r.content
    except requests.RequestException:
        pass
    return None


BASE_GENRE = "Audiobook"


def genre_list(genres: list[str] | None) -> list[str]:
    """What goes in the genre tag: always "Audiobook" first, then the book's
    broad genres (Audible's top level, e.g. "Science Fiction & Fantasy")."""
    out = [BASE_GENRE]
    for g in genres or []:
        g = (g or "").strip()
        if g and g.lower() not in {o.lower() for o in out}:
            out.append(g)
    return out


def set_genres(path: str, genres: list[str] | None) -> bool:
    """Rewrite only the genre tag of a built .m4b. False if it already matched."""
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    want = genre_list(genres)
    if [str(g) for g in f.tags.get("©gen", [])] == want:
        return False
    f.tags["©gen"] = want
    f.save()
    return True


def read_asin(path: str) -> str:
    try:
        t = MP4(path).tags or {}
        v = (t.get("----:com.apple.iTunes:ASIN") or [b""])[0]
        return bytes(v).decode("utf-8", "replace").strip()
    except Exception:
        return ""


def tag(path: str, meta: dict) -> None:
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    t = f.tags
    t["©nam"] = [meta["title"]]
    t["©alb"] = [meta["title"]]
    t["©ART"] = [meta["author"]]  # the AUTHOR is the artist, never the narrator
    t["aART"] = [meta["author"]]
    if meta.get("narrator"):
        t["©wrt"] = [meta["narrator"]]  # composer = narrator (Plex/Prologue/Audiobookshelf convention)
    t["©gen"] = genre_list(meta.get("genres"))
    if meta.get("year"):
        t["©day"] = [str(meta["year"])]
    if meta.get("summary"):
        t["desc"] = [meta["summary"][:250]]
        t["ldes"] = [meta["summary"]]
        t["©cmt"] = [meta["summary"]]
    if meta.get("series"):
        s = meta["series"] + (f" #{meta['series_index']}" if meta.get("series_index") else "")
        t["©grp"] = [s]
        t["----:com.apple.iTunes:SERIES"] = [MP4FreeForm(meta["series"].encode())]
        if meta.get("series_index"):
            t["----:com.apple.iTunes:SERIES-PART"] = [MP4FreeForm(str(meta["series_index"]).encode())]
    if meta.get("publisher"):
        t["----:com.apple.iTunes:PUBLISHER"] = [MP4FreeForm(meta["publisher"].encode())]
    if meta.get("asin"):
        t["----:com.apple.iTunes:ASIN"] = [MP4FreeForm(meta["asin"].encode())]
    if meta.get("narrator"):
        t["----:com.apple.iTunes:NARRATOR"] = [MP4FreeForm(meta["narrator"].encode())]
    t["stik"] = [2]  # media kind: audiobook
    if meta.get("cover_bytes"):
        fmt = MP4Cover.FORMAT_PNG if meta["cover_bytes"][:4] == b"\x89PNG" else MP4Cover.FORMAT_JPEG
        t["covr"] = [MP4Cover(meta["cover_bytes"], imageformat=fmt)]
    f.save()
