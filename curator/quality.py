"""Which copy of a duplicate wins.

Order: complete (not truncated) > lossless > bit depth > sample rate >
bitrate > codec > tidy file name. A 24-bit/96 kHz FLAC beats a 16-bit/44.1
kHz FLAC, any lossless file beats any lossy one, and between lossy files
the higher bitrate wins (so MP3 320 beats V0, which averages ~245 kb/s).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

LOSSLESS = {"FLAC", "ALAC", "WAV", "AIFF", "APE", "WavPack", "TTA", "DSD Stream File", "Monkey's Audio"}
# Tie-breaker only, between lossy files of the same bitrate.
CODEC_PREF = {"Opus": 5, "AAC": 4, "Vorbis": 3, "MP3": 2, "Windows Media": 1}

# "Song (1).mp3" (Picard / Windows copies) or "Song.1.mp3" (beets collisions)
COPY_SUFFIX = re.compile(r"(?: \(\d+\)|\.\d+)(?=\.[^.]+$)")


@dataclass
class Q:
    format: str
    bitrate: int  # bits/s
    bitdepth: int
    samplerate: int
    length: float
    path: str

    @property
    def lossless(self) -> bool:
        return self.format in LOSSLESS

    def label(self) -> str:
        if self.lossless:
            sr = f"{self.samplerate / 1000:g} kHz" if self.samplerate else ""
            bd = f"{self.bitdepth}-bit " if self.bitdepth else ""
            return f"{self.format} {bd}{sr}".strip()
        return f"{self.format} {round(self.bitrate / 1000)} kb/s"


def from_item(item) -> Q:
    return Q(item.format or "", int(item.bitrate or 0), int(item.bitdepth or 0), int(item.samplerate or 0),
             float(item.length or 0), os.fsdecode(item.path))


def rank(qs: list[Q]) -> list[int]:
    """Indexes of qs, best first."""
    longest = max((q.length for q in qs), default=0)

    def key(i: int):
        q = qs[i]
        complete = 1 if q.length >= longest - 5 else 0
        name_ok = 0 if COPY_SUFFIX.search(os.path.basename(q.path)) else 1
        return (complete, 1 if q.lossless else 0,
                q.bitdepth if q.lossless else 0, q.samplerate if q.lossless else 0,
                0 if q.lossless else q.bitrate, CODEC_PREF.get(q.format, 0),
                name_ok, -len(q.path))

    return sorted(range(len(qs)), key=key, reverse=True)


def clean_name(path: str) -> str:
    """Path without a copy suffix: 'x/05 Song (1).mp3' -> 'x/05 Song.mp3'."""
    d, b = os.path.split(path)
    return os.path.join(d, COPY_SUFFIX.sub("", b))
