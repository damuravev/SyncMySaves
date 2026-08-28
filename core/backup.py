from __future__ import annotations

import shutil
import time
from datetime import datetime
from pathlib import Path

from .transport import Transport


class BackupManager:
    def __init__(self, root: Path, retention_days: int):
        self.root = root
        self.retention_days = max(0, retention_days)

    def cleanup(self) -> None:
        if not self.root.exists():
            return
        cutoff = time.time() - self.retention_days * 86400
        for path in self.root.iterdir():
            try:
                if path.is_dir() and path.stat().st_mtime < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass

    def backup_file(self, transport: Transport, relative_path: str, game_id: str, side: str) -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        target = self.root / stamp / game_id / side / Path(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with transport.open_read(relative_path) as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        return target
