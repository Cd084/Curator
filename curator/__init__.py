"""Curator. The version is bumped by hand for releases (tag vX.Y.Z); the
Docker build adds the commit and build date so any image can be traced."""

import os

__version__ = "0.2.0"

COMMIT = os.environ.get("CURATOR_COMMIT", "")[:7]   # set by the Docker build
BUILT = os.environ.get("CURATOR_BUILT", "")         # ISO date of the build


def version_label() -> str:
    """e.g. "0.2.0 (ec4f33b)", or "0.2.0 (dev)" when run from source."""
    return f"{__version__} ({COMMIT or 'dev'})"
