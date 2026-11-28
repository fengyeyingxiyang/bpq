"""Size-limited runtime logging for the standalone BPQ application."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

RUNTIME_LOG_NAME = ".bpq-runtime.log"
RUNTIME_LOG_MAX_BYTES = 5 * 1024 * 1024
RUNTIME_LOG_BACKUPS = 2


def create_runtime_handler(
    directory: str | Path,
    *,
    max_bytes: int = RUNTIME_LOG_MAX_BYTES,
    backup_count: int = RUNTIME_LOG_BACKUPS,
) -> RotatingFileHandler:
    """Create a UTF-8 runtime log capped at max_bytes with a small fixed history."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        root / RUNTIME_LOG_NAME,
        maxBytes=max(1, int(max_bytes)),
        backupCount=max(0, int(backup_count)),
        encoding="utf-8",
        delay=True,
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    return handler


def configure_runtime_logging(directory: str | Path) -> RotatingFileHandler:
    """Route application and Uvicorn logs to the bounded runtime log."""
    handler = create_runtime_handler(directory)
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return handler
