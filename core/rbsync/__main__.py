"""Sidecar entry point: ``python -m rbsync`` speaks JSON-RPC on stdio."""

from __future__ import annotations

import logging
import logging.handlers
import sys

from . import paths
from .api import build_server

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 3


def configure_logging() -> None:
    """Log to stderr and to a size-capped file in the config dir.

    The packaged app discards the sidecar's stderr, so without the file a
    failure in the field leaves no traceback anywhere. stdout is the RPC
    channel and must stay clean.
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(LOG_FORMAT)

    stderr = logging.StreamHandler(sys.stderr)
    stderr.setFormatter(formatter)
    root.addHandler(stderr)

    try:
        handler = logging.handlers.RotatingFileHandler(
            paths.log_path(), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8",
        )
    except OSError:
        root.warning("could not open the log file; logging to stderr only", exc_info=True)
        return
    handler.setFormatter(formatter)
    root.addHandler(handler)


def main() -> int:
    configure_logging()
    build_server().serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
