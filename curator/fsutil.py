"""Small filesystem helpers shared by the inbox watcher and importers."""

from __future__ import annotations

import os


def signature(path: str) -> tuple[str, float]:
    """(file count + total size, newest mtime) of a file or folder."""
    if os.path.isfile(path):
        st = os.stat(path)
        return f"{st.st_size}", st.st_mtime
    newest, total, count = os.stat(path).st_mtime, 0, 0
    for d, _, files in os.walk(path):
        for f in files:
            try:
                st = os.stat(os.path.join(d, f))
            except OSError:
                continue
            newest = max(newest, st.st_mtime)
            total += st.st_size
            count += 1
    return f"{count}:{total}", newest


def current_sig(path: str) -> str:
    """Signature to store after Curator itself changed a drop, so the inbox
    watcher doesn't mistake Curator's own moves for new files."""
    try:
        return signature(path)[0] if os.path.exists(path) else ""
    except OSError:
        return ""
