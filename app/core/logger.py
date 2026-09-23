from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import time


def setup_logging(directory: Path, level: str, max_bytes: int, backup_count: int, retention_days: int) -> logging.Logger:
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - max(0, retention_days) * 86400
    for file in directory.glob("savesync.log*"):
        try:
            if file.stat().st_mtime < cutoff:
                file.unlink()
        except OSError:
            pass

    logger = logging.getLogger("savesync")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    file_handler = RotatingFileHandler(
        directory / "savesync.log",
        maxBytes=max(1024, int(max_bytes)),
        backupCount=max(1, int(backup_count)),
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)
    return logger
