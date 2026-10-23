from __future__ import annotations

import posixpath
import stat
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from typing import Any

import paramiko

from .errors import TransportError
from .models import FileInfo
from .progress import ScanCallback, ScanProgress
from .sftp_upload import PipelinedUpload
from .transport import Transport


class SftpTransport(Transport):
    def __init__(self, sftp: Any, root: str, scan_channels: int = 1, scan_timeout: float = 30):
        if type(scan_channels) is not int or scan_channels not in (1, 2, 4, 8):
            raise ValueError("scan_channels должен быть 1, 2, 4 или 8")
        if not 0 < scan_timeout < float("inf"):
            raise ValueError("scan_timeout должен быть положительным конечным числом")
        self.sftp = sftp
        self.root = root.rstrip("/") or "/"
        self.scan_channels = scan_channels
        self.scan_timeout = scan_timeout
        self.last_scan_directories: set[str] = set()
        self._directories: set[str] = set()

    def _path(self, relative_path: str) -> str:
        clean = relative_path.replace("\\", "/").lstrip("/")
        return posixpath.join(self.root, clean) if clean else self.root

    def scan_with_progress(self, callback: ScanCallback, subdir: str = "") -> dict[str, FileInfo]:
        return self.scan(subdir, progress_callback=callback)

    def _open_scan_client(self):
        """Open a bounded, scan-only channel on the existing SSH connection."""
        ssh = self.sftp.get_channel().get_transport()
        channel = ssh.open_session(window_size=8 * 1024 * 1024, timeout=self.scan_timeout)
        # settimeout alone does not bound Paramiko's subsystem acknowledgement.
        watchdog = threading.Timer(self.scan_timeout, channel.close)
        watchdog.name = "sftp-scan-open-timeout"
        try:
            channel.settimeout(self.scan_timeout)
            watchdog.start()
            channel.invoke_subsystem("sftp")
            return paramiko.SFTPClient(channel)
        except BaseException:
            channel.close()
            raise
        finally:
            watchdog.cancel()
            if watchdog.ident is not None:
                watchdog.join()

    def _entries(self, client, path):
        if isinstance(client, paramiko.SFTPClient):
            channel = client.get_channel()
            watchdog = threading.Timer(self.scan_timeout, channel.close)
            watchdog.name = "sftp-scan-directory-timeout"
            watchdog.start()
            try:
                yield from client.listdir_iter(path, read_aheads=8)
                if channel.closed or channel.eof_received or not channel.get_transport().is_active():
                    raise EOFError("SFTP-канал закрыт при обходе")
            finally:
                watchdog.cancel()
                watchdog.join()
        else:
            yield from client.listdir_attr(path)

    def _list_directory(self, client, path):
        with closing(self._entries(client, path)) as entries:
            return list(entries)

    def scan(self, subdir: str = "", progress_callback: ScanCallback | None = None,
             *, cancel_event: threading.Event | None = None) -> dict[str, FileInfo]:
        base = self._path(subdir)
        result: dict[str, FileInfo] = {}
        self.last_scan_directories = set()
        self.last_scan_opaque_paths = set()
        progress = ScanProgress(progress_callback)
        directories: set[str] = set()
        clients = [self.sftp]
        executor = None
        channel = self.sftp.get_channel() if isinstance(self.sftp, paramiko.SFTPClient) else None
        old_timeout = channel.gettimeout() if channel is not None else None
        succeeded = False

        def check_cancelled():
            if cancel_event is not None and cancel_event.is_set():
                raise TransportError("Сканирование SFTP отменено")

        def consume(remote_dir, prefix, entries):
            children = []
            names = set()
            for entry in entries:
                check_cancelled()
                name = entry.filename
                if not name or name in (".", "..") or "/" in name or "\\" in name:
                    raise TransportError(f"Некорректное SFTP-имя в папке {remote_dir!r}")
                if name in names:
                    raise TransportError(f"Повторное SFTP-имя в папке {remote_dir!r}: {name!r}")
                names.add(name)
                child = posixpath.join(remote_dir, name)
                rel = posixpath.join(prefix, name) if prefix else name
                if stat.S_ISDIR(entry.st_mode):
                    children.append((child, rel))
                    progress.directory_found()
                elif stat.S_ISREG(entry.st_mode):
                    if rel in result:
                        raise TransportError(f"Повторный путь в SFTP-обходе: {rel!r}")
                    result[rel] = FileInfo(rel, int(entry.st_size), float(entry.st_mtime))
                    progress.file_found()
                else:
                    self.last_scan_opaque_paths.add(rel)
                # Symlinks are never followed, including directory links.
            directories.add(remote_dir)
            self.last_scan_directories.add(prefix)
            progress.directory_done()
            return children

        try:
            check_cancelled()
            if channel is not None:
                channel.settimeout(self.scan_timeout)
            if self.scan_channels == 1:
                pending = [(base, "")]
                while pending:
                    check_cancelled()
                    remote_dir, prefix = pending.pop()
                    progress.directory_started(prefix)
                    with closing(self._entries(self.sftp, remote_dir)) as entries:
                        children = consume(remote_dir, prefix, entries)
                    pending.extend(reversed(children))
            else:
                for _ in range(self.scan_channels - 1):
                    check_cancelled()
                    clients.append(self._open_scan_client())
                executor = ThreadPoolExecutor(max_workers=self.scan_channels, thread_name_prefix="sftp-scan")
                # Only the coordinator owns the queue, results and progress.
                # Each client has at most one outstanding directory listing.
                pending = deque([(base, "")])
                idle = deque(clients)
                active = {}
                discovered = {base}
                while pending or active:
                    check_cancelled()
                    while pending and idle:
                        remote_dir, prefix = pending.popleft()
                        client = idle.popleft()
                        progress.directory_started(prefix)
                        future = executor.submit(self._list_directory, client, remote_dir)
                        active[future] = (client, remote_dir, prefix, time.monotonic())
                    ready, _ = wait(active, timeout=0.05, return_when=FIRST_COMPLETED)
                    for future in ready:
                        client, remote_dir, prefix, _ = active.pop(future)
                        progress.directory_started(prefix)
                        for child in consume(remote_dir, prefix, future.result()):
                            if child[0] in discovered:
                                raise TransportError(f"Повторная папка в SFTP-обходе: {child[0]!r}")
                            discovered.add(child[0])
                            pending.append(child)
                        idle.append(client)
                    if any(not future.done() and time.monotonic() - task[3] >= self.scan_timeout
                           for future, task in active.items()):
                        raise TimeoutError("Таймаут чтения удалённой папки")
                # Empty pending alone is insufficient: in-flight listings can
                # discover children. Both queues must be empty to finish.
            check_cancelled()
            progress.finish()
            self._directories.update(directories)
            succeeded = True
            return result
        except BaseException as exc:
            self.last_scan_directories = set()
            progress.fail(f"Ошибка SFTP-сканирования: {type(exc).__name__}; синхронизация игры отменена")
            if not isinstance(exc, Exception):
                raise
            raise TransportError(f"Не удалось полностью просканировать SFTP {base!r}: {exc}") from exc
        finally:
            # Closing channels interrupts blocked reads before joining workers.
            # A failed primary listing may leave unread packets: never reuse it.
            for client in clients[1:] if succeeded else clients:
                try:
                    client.close()
                except Exception:
                    pass
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
            if channel is not None and succeeded:
                channel.settimeout(old_timeout)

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
            if isinstance(file, paramiko.SFTPFile):
                upload = PipelinedUpload(file)
                try:
                    yield upload
                except BaseException:
                    try:
                        upload.close()
                    except Exception:
                        pass  # Preserve the original read/write/cancellation error.
                    raise
                else:
                    upload.close()
                return
            # Alternate transports/test doubles retain the ordinary file API.
            set_pipelined = getattr(file, "set_pipelined", None)
            if callable(set_pipelined):
                set_pipelined(True)
            yield file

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
        except Exception as exc:
            # Standard SFTP v3 rename cannot atomically overwrite an existing
            # file. Fail closed if the server lacks posix-rename or rejects it.
            raise TransportError(f"Не удалось атомарно заменить удаленный файл {target}: {exc}") from exc

    def remove(self, relative_path: str) -> None:
        try:
            self.sftp.remove(self._path(relative_path))
        except FileNotFoundError:
            pass

    def set_mtime(self, relative_path: str, mtime: float) -> None:
        self.sftp.utime(self._path(relative_path), (mtime, mtime))

    def remove_empty_directory(self, relative_path: str) -> bool:
        self._check_directory_path(relative_path)
        path = self._path(relative_path)
        try:
            self.sftp.rmdir(path)
        except FileNotFoundError:
            self._directories.discard(path)
            return False
        except OSError:
            # SFTP v3 often reports a nonempty directory as a generic Failure.
            # Recheck without deleting contents; rmdir remains the atomic guard.
            try:
                if self._list_directory(self.sftp, path):
                    return False
            except FileNotFoundError:
                self._directories.discard(path)
                return False
            raise
        self._directories.discard(path)
        return True

    def close(self) -> None:
        try:
            self.sftp.close()
        except Exception:
            pass
