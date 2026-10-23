from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import time

from .retention import is_link


class ByteRotatingFileHandler(RotatingFileHandler):
    def shouldRollover(self, record):
        # The standard handler counts characters, underestimating UTF-8 Russian
        # messages. tell() and the configured limit both describe bytes.
        if self.stream is None:
            self.stream = self._open()
        self.stream.seek(0, 2)
        size = self.stream.tell()
        message = (self.format(record) + self.terminator).replace("\n", os.linesep)
        return size > 0 and size + len(message.encode(self.encoding, self.errors or "strict")) >= self.maxBytes


def setup_logging(directory: Path, level: str, max_bytes: int, backup_count: int, retention_days: int) -> logging.Logger:
    logger = logging.getLogger("syncmysaves")
    # A downloaded common policy can reconfigure logging during the same run.
    # Close files before rotation/cleanup, including on Windows.
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - max(0, retention_days) * 86400
    for file in directory.iterdir():
        match = re.fullmatch(r"syncmysaves\.log(?:\.([1-9]\d*))?", file.name)
        if match is None:
            continue
        try:
            if is_link(file):
                raise ValueError(f"Журнал не должен быть ссылкой: {file}")
            if not file.is_file():
                continue
            if file.stat().st_mtime < cutoff or (match[1] and int(match[1]) > max(1, int(backup_count))):
                file.unlink()
        except OSError:
            pass

    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    file_handler = ByteRotatingFileHandler(
        directory / "syncmysaves.log",
        maxBytes=max(1, int(max_bytes)),
        backupCount=max(1, int(backup_count)),
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)
    return logger
