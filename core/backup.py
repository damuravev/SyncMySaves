from __future__ import annotations

import os
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .models import FileInfo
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

    def backup_game(self, game_id: str,
                    sides: dict[str, tuple[Transport, dict[str, FileInfo]]]) -> Path:
        """Publish one complete pre-sync snapshot, or leave no partial backup."""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=self.root) as temporary:
            staging = Path(temporary) / stamp
            for side, (transport, files) in sides.items():
                for relative_path, info in sorted(files.items()):
                    target = staging / game_id / side / Path(relative_path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with transport.open_read(relative_path) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    if target.stat().st_size != info.size:
                        raise IOError(f"Размер файла изменился при резервировании: {relative_path}")
                    os.utime(target, (info.mtime, info.mtime))
            target = self.root / stamp
            staging.rename(target)
        return target / game_id
