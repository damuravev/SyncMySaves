from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from .models import FileInfo
from .progress import ScanCallback, ScanProgress
from .transport import Transport


class LocalTransport(Transport):
    def __init__(self, root: str | Path, *, require_existing_root: bool = False):
        self.root = Path(root).expanduser()
        self.require_existing_root = require_existing_root
        self.last_scan_directories: set[str] = set()

    def _check_root(self) -> None:
        if self.require_existing_root and not self.root.is_dir():
            raise FileNotFoundError(f"Папка недоступна: {self.root}")

    def _path(self, relative_path: str) -> Path:
        return self.root / Path(relative_path)

    def scan_with_progress(self, callback: ScanCallback, subdir: str = "") -> dict[str, FileInfo]:
        return self.scan(subdir, progress_callback=callback)

    def scan(self, subdir: str = "", progress_callback: ScanCallback | None = None) -> dict[str, FileInfo]:
        self.last_scan_directories = set()
        self.last_scan_opaque_paths = set()
        self._check_root()
        base = self._path(subdir)
        progress = ScanProgress(progress_callback)
        if not base.exists():
            progress.directory_done()
            progress.finish()
            return {}
        result: dict[str, FileInfo] = {}
        pending = [(base, "")]
        directories = set()
        while pending:
            directory, prefix = pending.pop()
            progress.directory_started(prefix)
            children = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    rel = f"{prefix}/{entry.name}" if prefix else entry.name
                    if entry.is_symlink():
                        self.last_scan_opaque_paths.add(rel)
                    if os.name == "nt":
                        link_info = entry.stat(follow_symlinks=False)
                        if getattr(link_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            self.last_scan_opaque_paths.add(rel)
                            if stat.S_ISDIR(link_info.st_mode):
                                continue  # Junctions must not expose another tree to merging.
                    if entry.is_dir(follow_symlinks=False):
                        children.append((Path(entry.path), rel))
                        progress.directory_found()
                    elif entry.is_file():
                        info = entry.stat()
                        result[rel] = FileInfo(rel, info.st_size, info.st_mtime)
                        progress.file_found()
                    else:
                        self.last_scan_opaque_paths.add(rel)
            progress.directory_done()
            directories.add(prefix)
            pending.extend(reversed(children))
        self.last_scan_directories = directories
        progress.finish()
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
        self._check_root()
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

    def remove_empty_directory(self, relative_path: str) -> bool:
        self._check_directory_path(relative_path)
        self._check_root()
        try:
            self._path(relative_path).rmdir()
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR):
                return False
            raise
        return True

    def close(self) -> None:
        return None
