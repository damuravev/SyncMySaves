from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from .models import FileInfo
from .transport import Transport
from .retention import DEFAULT_RETENTION_DAYS, is_link


@dataclass
class DuplicateSnapshot:
    side: str
    transport: Transport
    files: dict[str, FileInfo]
    hashes: dict[str, str]
    directories: set[str]


def select_backup_files(files: dict[str, FileInfo], changed_paths: set[str]) -> dict[str, FileInfo]:
    """Keep the existing save folders affected by an overwrite or deletion.

    A save group is the file's parent folder, including its descendants. Files
    directly in the game root form a group without pulling in other save folders.
    New files have no previous version and do not trigger a snapshot.
    """
    folders = {PurePosixPath(path).parent for path in changed_paths if path in files}
    root = PurePosixPath(".")
    selected = {}
    for path, info in files.items():
        parent = PurePosixPath(path).parent
        if parent in folders or any(folder != root and folder in parent.parents for folder in folders):
            selected[path] = info
    return selected


class BackupManager:
    def __init__(self, root: Path, retention_days: int = DEFAULT_RETENTION_DAYS):
        self.root = root
        self.retention_days = max(0, retention_days)

    def cleanup(self) -> None:
        if not self.root.exists() or is_link(self.root):
            return
        cutoff = time.time() - self.retention_days * 86400
        for path in self.root.iterdir():
            try:
                if not re.fullmatch(r"\d{8}_\d{6}_\d{6}", path.name):
                    continue
                created = datetime.strptime(path.name, "%Y%m%d_%H%M%S_%f").timestamp()
                if created < cutoff and self._is_snapshot(path):
                    shutil.rmtree(path)
            except (OSError, ValueError):
                pass

    @staticmethod
    def _is_snapshot(path: Path) -> bool:
        # The established format has no marker file. Require both its timestamp
        # and game/side layout; an arbitrary old folder is never a snapshot.
        if is_link(path) or not path.is_dir():
            return False
        games = list(path.iterdir())
        if not games:
            return False
        sides = {name + suffix for name in ("windows", "linux", "steamos", "local", "storage")
                 for suffix in ("", "_left", "_right")}
        sides.update(("unicode_duplicates", "temporary_files"))
        for game in games:
            if is_link(game) or not game.is_dir():
                return False
            locations = list(game.iterdir())
            if not locations or any(is_link(side) or not side.is_dir() or side.name not in sides
                                    for side in locations):
                return False
            for side in locations:
                if side.name in ("unicode_duplicates", "temporary_files"):
                    manifest = side / "manifest.json"
                    if is_link(manifest) or not manifest.is_file():
                        return False
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("sides"), list):
                        return False
                # Never traverse links or junctions, even deep inside a snapshot.
                for directory, folders, files in os.walk(side, followlinks=False):
                    if any(is_link(Path(directory) / name) for name in folders + files):
                        return False
        return True

    def backup_game(self, game_id: str,
                    sides: dict[str, tuple[Transport, dict[str, FileInfo]]]) -> Path:
        """Publish the selected save groups together, or leave no partial backup."""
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

    def backup_duplicates(self, game_id: str, snapshots: list[DuplicateSnapshot]) -> Path:
        """Store exact Unicode paths in a manifest, with collision-free numbered blobs."""
        return self._backup_exact_files(game_id, snapshots, "unicode_duplicates", "Unicode-дублей")

    def backup_temporary_files(self, game_id: str, snapshots: list[DuplicateSnapshot]) -> Path:
        return self._backup_exact_files(game_id, snapshots, "temporary_files", "временных файлов")

    def _backup_exact_files(self, game_id: str, snapshots: list[DuplicateSnapshot],
                            category: str, description: str) -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=self.root) as temporary:
            staging = Path(temporary) / stamp
            folder = staging / game_id / category
            folder.mkdir(parents=True)
            manifest = {"version": 1, "sides": []}
            for index, snapshot in enumerate(snapshots, 1):
                record = {"side": snapshot.side, "directories": sorted(snapshot.directories), "files": []}
                for number, (path, info) in enumerate(sorted(snapshot.files.items()), 1):
                    stored = f"files/{index:04d}/{number:06d}/{posixpath.basename(path)}"
                    target = folder / stored
                    target.parent.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha256()
                    with snapshot.transport.open_read(path) as src, target.open("wb") as dst:
                        while chunk := src.read(1024 * 1024):
                            dst.write(chunk)
                            digest.update(chunk)
                    if target.stat().st_size != info.size or digest.hexdigest() != snapshot.hashes[path]:
                        raise IOError(f"Файл изменился при резервировании {description}: {path}")
                    os.utime(target, (info.mtime, info.mtime))
                    record["files"].append({"path": path, "stored": stored, "size": info.size,
                                            "mtime": info.mtime, "sha256": digest.hexdigest()})
                manifest["sides"].append(record)
            (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            target = self.root / stamp
            staging.rename(target)
        return target / game_id / category
