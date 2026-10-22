from __future__ import annotations

import errno
import os
from pathlib import Path

from .errors import SyncMySavesError


LOCK_HEADER = b"SyncMySaves OS lock v1\n"


def _process_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a process on Windows. Query a process
        # handle instead, without sending any signal or changing its state.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            # ERROR_INVALID_PARAMETER means this PID no longer exists. An
            # inaccessible process must be treated as alive, not overridden.
            return ctypes.get_last_error() != 87
        try:
            return kernel32.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: exited
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SingleInstanceLock:
    """An OS lock is released on crashes, including Windows TerminateProcess.

    Keep the file in place: unlinking an advisory lock would allow another
    process to lock a different file at the same path while we still own it.
    """

    def __init__(self, path: Path):
        self.path = path
        self.fd: int | None = None
        self._legacy = (SingleInstanceLock(path.with_name(".savesync.lock"))
                        if path.name == ".syncmysaves.lock" else None)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self._legacy is not None:
                self._legacy.__enter__()
            self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise SyncMySavesError("SyncMySaves уже запущен. Дождитесь завершения текущей синхронизации.") from exc
                raise

            content = os.read(self.fd, 128).strip()
            # Older releases used an exclusive file with only a PID in it.
            # Respect a live legacy owner; replace stale and empty markers.
            if content.isdigit() and _process_exists(int(content)):
                raise SyncMySavesError("SyncMySaves уже запущен (предыдущая версия). Завершите текущую синхронизацию.")
            os.lseek(self.fd, 0, os.SEEK_SET)
            os.write(self.fd, LOCK_HEADER + str(os.getpid()).encode("ascii") + b"\n")
            os.ftruncate(self.fd, os.lseek(self.fd, 0, os.SEEK_CUR))
        except BaseException:
            self._close()
            raise
        return self

    def _close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self._legacy is not None:
            self._legacy._close()

    def __exit__(self, exc_type, exc, tb):
        self._close()
