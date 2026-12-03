"""Settings from environment variables (see README). A few can be changed on
the Settings page; those are stored in the state database and win over env."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _secret(name: str) -> str:
    """NAME, or the contents of the file named by NAME_FILE (Docker secrets)."""
    path = _env(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return _env(name)


def _float(name: str, default: str) -> float:
    return float(_env(name, default) or default)


def _int(name: str, default: str) -> int:
    return int(_env(name, default) or default)


@dataclass
class Config:
    # Music
    music_library: str = field(default_factory=lambda: _env("MUSIC_LIBRARY", "/music"))
    music_inbox: str = field(default_factory=lambda: _env("MUSIC_INBOX", "/inbox/music"))
    music_quarantine: str = field(default_factory=lambda: _env("MUSIC_QUARANTINE", "/quarantine/music"))
    # Audiobooks
    books_library: str = field(default_factory=lambda: _env("BOOKS_LIBRARY", "/audiobooks"))
    books_inbox: str = field(default_factory=lambda: _env("BOOKS_INBOX", "/inbox/audiobooks"))
    books_quarantine: str = field(default_factory=lambda: _env("BOOKS_QUARANTINE", "/quarantine/audiobooks"))
    books_legacy: str = field(default_factory=lambda: _env("BOOKS_LEGACY", ""))  # old library to migrate from
    audible_region: str = field(default_factory=lambda: _env("AUDIBLE_REGION", "us"))

    # Plex
    plex_url: str = field(default_factory=lambda: _env("PLEX_URL").rstrip("/"))
    plex_token: str = field(default_factory=lambda: _secret("PLEX_TOKEN"))

    # Local LLM (optional, helps read messy audiobook folder names)
    ollama_url: str = field(default_factory=lambda: _env("OLLAMA_URL").rstrip("/"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "qwen3.5:9b"))

    # Optional keys
    fanart_api_key: str = field(default_factory=lambda: _secret("FANART_API_KEY"))
    acoustid_api_key: str = field(default_factory=lambda: _secret("ACOUSTID_API_KEY"))

    # Behaviour (also editable on the Settings page)
    music_auto_distance: float = field(default_factory=lambda: _float("MUSIC_AUTO_DISTANCE", "0.06"))
    music_loose_max: int = field(default_factory=lambda: _int("MUSIC_LOOSE_MAX", "3"))
    book_auto_score: float = field(default_factory=lambda: _float("BOOK_AUTO_SCORE", "0.82"))
    quarantine_days: int = field(default_factory=lambda: _int("QUARANTINE_DAYS", "30"))
    settle_seconds: int = field(default_factory=lambda: _int("SETTLE_SECONDS", "120"))
    inbox_poll_seconds: int = field(default_factory=lambda: _int("INBOX_POLL_SECONDS", "60"))
    sync_at: str = field(default_factory=lambda: _env("SYNC_AT", "04:00"))  # nightly library sync, "" = off
    book_workers: int = field(default_factory=lambda: _int("BOOK_WORKERS", "1"))
    lyrics: bool = field(default_factory=lambda: _env("LYRICS", "true").lower() == "true")
    replaygain: bool = field(default_factory=lambda: _env("REPLAYGAIN", "true").lower() == "true")

    data_dir: str = field(default_factory=lambda: _env("DATA_DIR", "/data"))
    admin_password: str = field(default_factory=lambda: _secret("ADMIN_PASSWORD"))
    port: int = field(default_factory=lambda: _int("PORT", "8585"))

    EDITABLE = ("music_auto_distance", "book_auto_score", "quarantine_days", "sync_at", "ollama_model")

    def apply_overrides(self, values: dict) -> None:
        for k, v in values.items():
            if k in self.EDITABLE and v not in (None, ""):
                cur = getattr(self, k)
                setattr(self, k, type(cur)(v))

    @property
    def user_agent(self) -> str:
        from . import __version__
        return f"Curator/{__version__} ( https://github.com/Cd084/Curator )"


cfg = Config()
