from __future__ import annotations

import posixpath

from .backup import BackupManager, DuplicateSnapshot
from .errors import TransportError
from .file_filter import FileSelector
from .normalized_transport import NormalizedTransport, normalize_path
from .verifier import sha256_file


def temporary_target(path: str, suffix: str) -> str | None:
    for ending in sorted({suffix, ".savesync.tmp", ".syncmysaves.tmp"} - {""}, key=len, reverse=True):
        if path.endswith(ending):
            target = path[:-len(ending)]
            if target and not target.endswith("/"):
                return target
    return None


def cleanup_temporary_files(game_id: str, game_name: str,
                            transports: tuple[NormalizedTransport, NormalizedTransport],
                            active_paths: set[str], selector: FileSelector, suffix: str,
                            backup: BackupManager, logger, dry_run: bool) -> None:
    """Archive orphaned transfer files before removing them, using exact raw paths."""
    snapshots = []
    targets = {}
    protected_directories = set()
    for path in active_paths:
        parent = posixpath.dirname(path)
        while True:
            protected_directories.add(parent)
            if not parent:
                break
            parent = posixpath.dirname(parent)
    for transport in transports:
        raw = transport.transport
        files = {}
        for path, info in transport.raw_files.items():
            target = temporary_target(normalize_path(path), suffix)
            if target is None or target in active_paths or not selector.allows(target):
                continue
            # Cleanup serves abandoned folders; leave active save trees alone.
            if posixpath.dirname(target) in protected_directories:
                continue
            if any(path == opaque or path.startswith(opaque + "/") for opaque in raw.last_scan_opaque_paths):
                continue
            # A target may have appeared since the initial scan or during copying.
            if any(side.exists(target) for side in transports):
                continue
            current = raw.file_info(path)
            if current is None:
                continue
            if current != info:
                raise TransportError(f"Временный файл изменился после сканирования: {path}")
            files[path] = info
            targets[(id(raw), path)] = target
        if files:
            if dry_run:
                for path in sorted(files):
                    logger.info("[%s] Пробный запуск: временный файл в %s был бы перенесён в бэкап: %s",
                                game_name, transport.side, path)
                continue
            hashes = {path: sha256_file(raw, path) for path in files}
            snapshots.append(DuplicateSnapshot(transport.side, raw, files, hashes, set()))
    if not snapshots:
        return

    location = backup.backup_temporary_files(game_id, snapshots)
    logger.info("[%s] Резервная копия оставшихся временных файлов: %s", game_name, location)

    def validate(snapshot, path):
        target = targets[(id(snapshot.transport), path)]
        if (snapshot.transport.file_info(path) != snapshot.files[path]
                or sha256_file(snapshot.transport, path) != snapshot.hashes[path]
                or any(side.exists(target) for side in transports)):
            raise TransportError(f"Временный файл или его сохранение изменились перед очисткой: {path}")

    # Validate both sides after the complete backup and before the first removal.
    for snapshot in snapshots:
        for path in snapshot.files:
            validate(snapshot, path)
    for snapshot in snapshots:
        for path in snapshot.files:
            validate(snapshot, path)
            snapshot.transport.remove(path)
            logger.info("[%s] Временный файл в %s перенесён в бэкап: %s", game_name, snapshot.side, path)
