from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from typing import BinaryIO

from .models import FileInfo


class Transport(ABC):
    @abstractmethod
    def scan(self, subdir: str = "") -> dict[str, FileInfo]: ...

    def file_info(self, relative_path: str) -> FileInfo | None:
        return self.scan().get(relative_path)

    @abstractmethod
    def exists(self, relative_path: str) -> bool: ...

    @abstractmethod
    def open_read(self, relative_path: str) -> AbstractContextManager[BinaryIO]: ...

    @abstractmethod
    def open_write(self, relative_path: str) -> AbstractContextManager[BinaryIO]: ...

    @abstractmethod
    def make_parent_dirs(self, relative_path: str) -> None: ...

    @abstractmethod
    def replace(self, source_relative: str, target_relative: str) -> None: ...

    @abstractmethod
    def remove(self, relative_path: str) -> None: ...

    @abstractmethod
    def set_mtime(self, relative_path: str, mtime: float) -> None: ...

    @abstractmethod
    def close(self) -> None: ...
