from __future__ import annotations

import os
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
        for path in base.rglob("*"):
            if path.is_file():
                rel = path.relative_to(base).as_posix()
                stat = path.stat()
                result[rel] = FileInfo(rel, stat.st_size, stat.st_mtime)
        return result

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
