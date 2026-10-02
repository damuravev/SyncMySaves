from __future__ import annotations

import os
import stat
from pathlib import Path

from .models import FileInfo
from .transport import Transport


class LocalTransport(Transport):
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser()

    def _path(self, relative_path: str) -> Path:
        return self.root / Path(relative_path)

    def scan(self, subdir: str = "") -> dict[str, FileInfo]:
        base = self._path(subdir)
        if not base.exists():
            return {}
        result: dict[str, FileInfo] = {}
        def walk(directory: Path, prefix: str = "") -> None:
            with os.scandir(directory) as entries:
                for entry in entries:
                    rel = f"{prefix}/{entry.name}" if prefix else entry.name
                    if entry.is_dir(follow_symlinks=False):
                        walk(Path(entry.path), rel)
                    elif entry.is_file():
                        info = entry.stat()
                        result[rel] = FileInfo(rel, info.st_size, info.st_mtime)

        walk(base)
        return result

    def file_info(self, relative_path: str) -> FileInfo | None:
        try:
            info = self._path(relative_path).stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return FileInfo(relative_path, info.st_size, info.st_mtime)

    def exists(self, relative_path: str) -> bool:
        return self._path(relative_path).exists()

    def open_read(self, relative_path: str):
        return self._path(relative_path).open("rb")

    def open_write(self, relative_path: str):
        self.make_parent_dirs(relative_path)
        return self._path(relative_path).open("wb")

    def make_parent_dirs(self, relative_path: str) -> None:
        self._path(relative_path).parent.mkdir(parents=True, exist_ok=True)

    def replace(self, source_relative: str, target_relative: str) -> None:
        self.make_parent_dirs(target_relative)
        os.replace(self._path(source_relative), self._path(target_relative))

    def remove(self, relative_path: str) -> None:
        try:
            self._path(relative_path).unlink()
        except FileNotFoundError:
            pass

    def set_mtime(self, relative_path: str, mtime: float) -> None:
        os.utime(self._path(relative_path), (mtime, mtime))

    def close(self) -> None:
        return None
