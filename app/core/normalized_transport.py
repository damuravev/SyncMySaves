from __future__ import annotations

import posixpath
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from typing import Callable, Iterator

from .comparison_cache import ComparisonCache
from .errors import TransportError
from .models import FileInfo
from .progress import ScanCallback
from .transport import Transport
from .verifier import sha256_file


def normalize_path(path: str) -> str:
    return unicodedata.normalize("NFC", path)


class _MultiWriter:
    def __init__(self, files):
        self.files = files

    def write(self, data: bytes) -> int:
        for file in self.files:
            written = file.write(data)
            if written is not None and written != len(data):
                raise IOError("Неполная запись файла")
        return len(data)


class NormalizedTransport(Transport):
    """Compare NFC names while performing I/O using the original on-disk names."""

    def __init__(self, transport: Transport, temp_suffix: str, side: str,
                 cache: ComparisonCache | None = None,
                 eligible: Callable[[str], bool] | None = None):
        self.transport = transport
        self.temp_suffix = temp_suffix
        self.side = side
        self.cache = cache
        self.eligible = eligible or (lambda path: not path.endswith(temp_suffix))
        self.aliases: dict[str, list[str]] = {}
        self.directories: dict[str, str] = {}
        self.checked: dict[str, tuple] = {}
        self.raw_files: dict[str, FileInfo] = {}
        self.raw_directories: set[str] = set()

    def scan(self, subdir: str = "", progress_callback: ScanCallback | None = None) -> dict[str, FileInfo]:
        if subdir:
            raise ValueError("NormalizedTransport поддерживает сканирование только корня игры")
        latest = {}

        def report(event):
            latest.update(event)
            # Name normalization and duplicate checks still follow the listing.
            progress_callback({**event, "scan_complete": False})

        raw_files = (self.transport.scan_with_progress(report) if progress_callback is not None
                     else self.transport.scan())
        groups: dict[str, list[str]] = {}
        directories: dict[str, set[str]] = {}
        self.raw_files = raw_files
        self.raw_directories = set(self.transport.last_scan_directories) - {""}
        for raw in self.raw_directories:
            directories.setdefault(normalize_path(raw), set()).add(raw)
        for raw in raw_files:
            groups.setdefault(normalize_path(raw), []).append(raw)
            parent = posixpath.dirname(raw)
            while parent:
                directories.setdefault(normalize_path(parent), set()).add(parent)
                parent = posixpath.dirname(parent)
        self.aliases = {path: sorted(names, key=lambda p: (p != path, p)) for path, names in groups.items()}
        self.directories = {path: min(names, key=lambda p: (p != path, p)) for path, names in directories.items()}
        result = {}
        checked = {}
        last_check_reported = None
        for path, names in self.aliases.items():
            if not self.eligible(path):
                continue
            infos = [raw_files[name] for name in names]
            if len(names) > 1:
                signature = tuple((name, info.size, info.mtime) for name, info in zip(names, infos))
                if self.checked.get(path) != signature:
                    if len({info.size for info in infos}) != 1:
                        self._conflict(names)
                    now = time.monotonic()
                    if progress_callback is not None and (last_check_reported is None or now - last_check_reported >= 0.25):
                        progress_callback({**latest, "scan_path": path, "scan_entry_type": "file",
                                           "scan_complete": False,
                                           "message": "Проверка совпадающих имён файлов…"})
                        last_check_reported = now
                    hashes = [self.cache.alias_hash(self.transport, self.side, name, info)
                              if self.cache is not None else sha256_file(self.transport, name)
                              for name, info in zip(names, infos)]
                    if len(set(hashes)) != 1:
                        self._conflict(names)
                checked[path] = signature
            # All aliases have equal content; use the latest date for conflict resolution.
            result[path] = FileInfo(path, infos[0].size, max(info.mtime for info in infos))
        self.checked = checked
        if progress_callback is not None:
            progress_callback({**latest, "scan_complete": True})
        return result

    def _conflict(self, names: list[str]) -> None:
        escaped = ", ".join(ascii(name) for name in names)
        raise TransportError(
            f"На стороне {self.side} одинаково выглядящие Unicode-имена содержат разные данные: {escaped}. "
            "Синхронизация игры отменена; сохраните обе версии под различимыми именами."
        )

    def _paths(self, path: str) -> list[str]:
        path = normalize_path(path)
        if self.temp_suffix and path.endswith(self.temp_suffix):
            target = path[:-len(self.temp_suffix)]
            return [raw + self.temp_suffix for raw in self._paths(target)]
        if path in self.aliases:
            return self.aliases[path]
        # New files must use an existing directory's actual spelling too.
        parent = posixpath.dirname(path)
        while parent:
            if parent in self.directories:
                return [self.directories[parent] + path[len(parent):]]
            parent = posixpath.dirname(parent)
        return [path]

    def prepare_destination(self, path: str, source: "NormalizedTransport") -> None:
        """Keep source spelling for new names and reuse even empty destination folders."""
        path = normalize_path(path)
        if path in self.aliases:
            return
        source_raw = source._paths(path)[0]
        parts = source_raw.split("/")
        target = source_raw
        for depth in range(len(parts) - 1, 0, -1):
            parent = normalize_path("/".join(parts[:depth]))
            if parent in self.directories:
                target = self.directories[parent] + "/" + "/".join(parts[depth:])
                break
        self.aliases[path] = [target]

    def exists(self, relative_path: str) -> bool:
        return any(self.transport.exists(path) for path in self._paths(relative_path))

    def open_read(self, relative_path: str):
        return self.transport.open_read(self._paths(relative_path)[0])

    def verify_hash(self, relative_path: str, expected: str) -> None:
        for path in self._paths(relative_path):
            if sha256_file(self.transport, path) != expected:
                raise IOError(f"SHA256 временного файла не совпадает с источником: {path}")

    @contextmanager
    def open_write(self, relative_path: str):
        with ExitStack() as stack:
            files = [stack.enter_context(self.transport.open_write(path)) for path in self._paths(relative_path)]
            yield _MultiWriter(files)

    def make_parent_dirs(self, relative_path: str) -> None:
        for path in self._paths(relative_path):
            self.transport.make_parent_dirs(path)
            parent = posixpath.dirname(path)
            while parent:
                self.directories.setdefault(normalize_path(parent), parent)
                parent = posixpath.dirname(parent)

    def replace(self, source_relative: str, target_relative: str) -> None:
        sources = self._paths(source_relative)
        targets = self._paths(target_relative)
        if len(sources) != len(targets):
            raise TransportError("Несогласованные варианты Unicode-имён временного и целевого файлов")
        for source, target in zip(sources, targets):
            self.transport.replace(source, target)
        self.aliases[normalize_path(target_relative)] = targets

    def remove(self, relative_path: str) -> None:
        for path in self._paths(relative_path):
            self.transport.remove(path)

    def prune_empty_directories(self, active_paths: set[str]) -> Iterator[str]:
        protected = set()
        for path in active_paths:
            parent = posixpath.dirname(normalize_path(path))
            while parent:
                protected.add(parent)
                parent = posixpath.dirname(parent)
        # Use raw names for every Unicode alias, including old empty folders
        # that cannot be inferred from the file list or comparison cache.
        candidates = (path for path in self.transport.last_scan_directories
                      if path and normalize_path(path) not in protected)
        for path in sorted(candidates, key=lambda p: (-p.count("/"), p)):
            if self.transport.remove_empty_directory(path):
                yield path

    def set_mtime(self, relative_path: str, mtime: float) -> None:
        for path in self._paths(relative_path):
            self.transport.set_mtime(path, mtime)

    def close(self) -> None:
        self.transport.close()
