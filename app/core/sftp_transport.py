from __future__ import annotations

import posixpath
import stat
from contextlib import contextmanager
from typing import Any

import paramiko

from .errors import TransportError
from .models import FileInfo
from .progress import ScanCallback, ScanProgress
from .transport import Transport


class SftpTransport(Transport):
    def __init__(self, sftp: Any, root: str):
        self.sftp = sftp
        self.root = root.rstrip("/") or "/"
        self._directories: set[str] = set()

    def _path(self, relative_path: str) -> str:
        clean = relative_path.replace("\\", "/").lstrip("/")
        return posixpath.join(self.root, clean) if clean else self.root

    def scan_with_progress(self, callback: ScanCallback, subdir: str = "") -> dict[str, FileInfo]:
        return self.scan(subdir, progress_callback=callback)

    def scan(self, subdir: str = "", progress_callback: ScanCallback | None = None) -> dict[str, FileInfo]:
        base = self._path(subdir)
        result: dict[str, FileInfo] = {}
        progress = ScanProgress(progress_callback)
        pending = [(base, "")]
        while pending:
            remote_dir, prefix = pending.pop()
            # Publish the directory before waiting for its network response.
            progress.directory_started(prefix, force=True)
            children = []
            try:
                if isinstance(self.sftp, paramiko.SFTPClient):
                    entries = self.sftp.listdir_iter(remote_dir, read_aheads=8)
                else:
                    entries = self.sftp.listdir_attr(remote_dir)
                # Fully drain this listing before opening a child directory:
                # Paramiko's iterator reads packets from the shared channel.
                for entry in entries:
                    child = posixpath.join(remote_dir, entry.filename)
                    rel = posixpath.join(prefix, entry.filename) if prefix else entry.filename
                    if stat.S_ISDIR(entry.st_mode):
                        children.append((child, rel))
                        progress.directory_found()
                    elif stat.S_ISREG(entry.st_mode):
                        result[rel] = FileInfo(rel, int(entry.st_size), float(entry.st_mtime))
                        progress.file_found()
                self._directories.add(remote_dir)
            except FileNotFoundError:
                pass
            progress.directory_done()
            pending.extend(reversed(children))
        progress.finish()
        return result

    def file_info(self, relative_path: str) -> FileInfo | None:
        try:
            info = self.sftp.stat(self._path(relative_path))
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return FileInfo(relative_path, int(info.st_size), float(info.st_mtime))

    def exists(self, relative_path: str) -> bool:
        try:
            self.sftp.stat(self._path(relative_path))
            return True
        except FileNotFoundError:
            return False

    @contextmanager
    def open_read(self, relative_path: str):
        path = self._path(relative_path)
        with self.sftp.open(path, "rb") as file:
            # Paramiko otherwise waits for each small SFTP READ response in turn.
            # Bound the pipeline rather than scheduling unlimited server requests.
            prefetch = getattr(file, "prefetch", None)
            if callable(prefetch):
                prefetch(file_size=self.sftp.stat(path).st_size, max_concurrent_requests=64)
            yield file

    @contextmanager
    def open_write(self, relative_path: str):
        self.make_parent_dirs(relative_path)
        with self.sftp.open(self._path(relative_path), "wb") as file:
            # Like Paramiko putfo(), send WRITE requests without waiting for
            # each response. Drain outstanding replies before the caller
            # verifies or publishes the temporary file.
            set_pipelined = getattr(file, "set_pipelined", None)
            if callable(set_pipelined):
                set_pipelined(True)
            yield file
            if isinstance(file, paramiko.SFTPFile):
                # Paramiko 3/4 register WRITE replies without a file owner;
                # close() can discard their errors. Drain pending requests
                # explicitly so failures never publish an incomplete file.
                while file._reqs:
                    self.sftp._read_response(file._reqs.popleft())

    def make_parent_dirs(self, relative_path: str) -> None:
        directory = posixpath.dirname(self._path(relative_path))
        if directory in self._directories:
            return
        current = "/" if directory.startswith("/") else ""
        for part in directory.split("/"):
            if not part:
                continue
            current = posixpath.join(current, part)
            if current in self._directories:
                continue
            try:
                self.sftp.mkdir(current)
            except OSError:
                # Cache only a directory that was actually created or exists.
                if not stat.S_ISDIR(self.sftp.stat(current).st_mode):
                    raise TransportError(f"Удалённый путь не является папкой: {current}")
            self._directories.add(current)

    def replace(self, source_relative: str, target_relative: str) -> None:
        source = self._path(source_relative)
        target = self._path(target_relative)
        self.make_parent_dirs(target_relative)
        try:
            self.sftp.posix_rename(source, target)
        except Exception:
            try:
                self.sftp.remove(target)
            except FileNotFoundError:
                pass
            try:
                self.sftp.rename(source, target)
            except Exception as exc:
                raise TransportError(f"Не удалось заменить удаленный файл {target}: {exc}") from exc

    def remove(self, relative_path: str) -> None:
        try:
            self.sftp.remove(self._path(relative_path))
        except FileNotFoundError:
            pass

    def set_mtime(self, relative_path: str, mtime: float) -> None:
        self.sftp.utime(self._path(relative_path), (mtime, mtime))

    def close(self) -> None:
        try:
            self.sftp.close()
        except Exception:
            pass
