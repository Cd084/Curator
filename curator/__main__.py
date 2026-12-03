"""python -m curator serve"""

from __future__ import annotations

import logging
import sys


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("beets").setLevel(logging.WARNING)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd != "serve":
        sys.exit("usage: python -m curator serve")
    from waitress import serve

    from . import service
    from .config import cfg
    from .web import app

    service.start()
    from .web import init_app
    init_app()  # session key must exist before the first request opens a session
    logging.info("Curator on port %s", cfg.port)
    serve(app, host="0.0.0.0", port=cfg.port, threads=8)


if __name__ == "__main__":
    main()
