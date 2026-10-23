from __future__ import annotations

import hashlib
import posixpath
from dataclasses import dataclass

from .backup import DuplicateSnapshot
from .errors import TransportError
from .models import FileInfo
from .normalized_transport import NormalizedTransport, normalize_path
from .verifier import sha256_file


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _preferred(paths) -> str:
    return min(paths, key=lambda p: (p != normalize_path(p), p))


@dataclass
class DirectoryMerge:
    normalized: NormalizedTransport
    roots: set[str]
    files: dict[str, FileInfo]
    hashes: dict[str, str]
    directories: set[str]
    targets: dict[str, str]
    target_directories: set[str]

    def snapshot(self, side: str) -> DuplicateSnapshot:
        return DuplicateSnapshot(side, self.normalized.transport, self.files, self.hashes, self.directories)

    def _affected(self, path: str) -> bool:
        return any(_inside(normalize_path(path), root) for root in self.roots)

    def validate(self) -> None:
        """Detect changed trees after all backups and before either side is modified."""
        raw = self.normalized.transport
        current = {p: i for p, i in raw.scan().items() if self._affected(p)}
        directories = {p for p in raw.last_scan_directories if self._affected(p)}
        if (current != self.files or directories != self.directories or
                any(self._affected(p) for p in raw.last_scan_opaque_paths)):
            raise TransportError(f"Папки изменились перед объединением Unicode-дублей в {self.normalized.side}")
        for path in self.files:
            if sha256_file(raw, path) != self.hashes[path]:
                raise TransportError(f"Файл изменился перед объединением Unicode-дублей: {path}")

    def apply(self, temp_suffix: str) -> None:
        raw = self.normalized.transport
        groups: dict[str, list[str]] = {}
        for path, target in self.targets.items():
            groups.setdefault(target, []).append(path)
        for directory in sorted(self.target_directories, key=lambda p: (p.count("/"), p)):
            raw.make_parent_dirs(directory + "/.syncmysaves-directory")
        # Publish and verify the entire union before removing any original file.
        for target, paths in sorted(groups.items()):
            source = target if target in paths else _preferred(paths)
            digest = self.hashes[source]
            if target not in paths:
                if raw.exists(target):
                    raise TransportError(f"Путь появился во время объединения Unicode-дублей: {target}")
                temporary = target + ".unicode" + temp_suffix
                raw.make_parent_dirs(temporary)
                try:
                    actual = hashlib.sha256()
                    size = 0
                    with raw.open_read(source) as src, raw.open_write(temporary) as dst:
                        while chunk := src.read(1024 * 1024):
                            dst.write(chunk)
                            actual.update(chunk)
                            size += len(chunk)
                    if size != self.files[source].size or actual.hexdigest() != digest:
                        raise TransportError(f"Файл изменился при объединении Unicode-дублей: {source}")
                    if sha256_file(raw, temporary) != digest:
                        raise TransportError(f"Ошибка SHA256 при объединении Unicode-дублей: {target}")
                    raw.set_mtime(temporary, max(self.files[p].mtime for p in paths))
                    if raw.exists(target):
                        raise TransportError(f"Путь появился во время объединения Unicode-дублей: {target}")
                    raw.replace(temporary, target)
                finally:
                    raw.remove(temporary)
            if sha256_file(raw, target) != digest:
                raise TransportError(f"Содержимое папок различается при объединении Unicode-дублей: {target}")
        for target, paths in sorted(groups.items()):
            for path in paths:
                if path == target:
                    continue
                if sha256_file(raw, path) != self.hashes[path] or sha256_file(raw, target) != self.hashes[path]:
                    raise TransportError(f"Файл изменился перед удалением Unicode-дубля: {path}")
                raw.remove(path)
            raw.set_mtime(target, max(self.files[p].mtime for p in paths))
        for path in sorted(self.directories - self.target_directories, key=lambda p: (-p.count("/"), p)):
            if not raw.remove_empty_directory(path) and raw.exists(path):
                raise TransportError(f"Папка перестала быть пустой при объединении Unicode-дублей: {path}")


def plan_directory_merge(transport: NormalizedTransport, logger) -> DirectoryMerge | None:
    """Consolidate only NFC-equivalent directories with fully eligible ordinary files."""
    directory_groups: dict[str, list[str]] = {}
    for raw in transport.raw_directories:
        directory_groups.setdefault(normalize_path(raw), []).append(raw)
    duplicates = {p for p, names in directory_groups.items() if len(names) > 1}
    roots = {p for p in duplicates if not any(p != q and _inside(p, q) for q in duplicates)}
    blocked = set(transport.transport.last_scan_opaque_paths)
    blocked.update(p for p in transport.raw_files if not transport.eligible(normalize_path(p)))
    for root in sorted(roots.copy()):
        if any(_inside(normalize_path(path), root) for path in blocked):
            logger.warning("[%s] Объединение Unicode-дублей пропущено: в %s есть исключённые файлы, ссылки или служебные данные",
                           transport.side, root)
            roots.remove(root)
    if not roots:
        return None

    def affected(path):
        return any(_inside(normalize_path(path), root) for root in roots)

    directories = {p for p in transport.raw_directories if affected(p)}
    files = {p: info for p, info in transport.raw_files.items() if affected(p)}
    if set(directory_groups) & {normalize_path(p) for p in files}:
        raise TransportError(f"Файл и папка имеют одинаковое Unicode-имя в {transport.side}")
    canonical = {}
    for key, names in sorted(directory_groups.items(), key=lambda item: (item[0].count("/"), item[0])):
        if not affected(key):
            continue
        parent = posixpath.dirname(key)
        chosen_parent = canonical.get(parent)
        if chosen_parent is None:
            canonical[key] = _preferred(names)
        else:
            existing = [p for p in names if posixpath.dirname(p) == chosen_parent]
            canonical[key] = (_preferred(existing) if existing else
                              chosen_parent + "/" + posixpath.basename(_preferred(names)))
    groups: dict[str, list[str]] = {}
    for path in files:
        groups.setdefault(normalize_path(path), []).append(path)
    hashes, targets = {}, {}
    for key, paths in groups.items():
        parent = canonical[posixpath.dirname(key)]
        existing = [p for p in paths if posixpath.dirname(p) == parent]
        target = parent + "/" + posixpath.basename(_preferred(existing or paths))
        for path in paths:
            hashes[path] = sha256_file(transport.transport, path)
            targets[path] = target
        if len({hashes[p] for p in paths}) != 1:
            transport._conflict(paths)
    return DirectoryMerge(transport, roots, files, hashes, directories, targets, set(canonical.values()))
