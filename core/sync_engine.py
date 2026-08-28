from __future__ import annotations

import shutil
from dataclasses import dataclass

from .backup import BackupManager
from .comparator import build_plan
from .models import ActionType, SyncAction
from .transport import Transport
from .verifier import sha256_file


@dataclass
class SyncStats:
    copied: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    final_paths: set[str] | None = None


class SyncEngine:
    def __init__(self, logger, dry_run: bool, tolerance: float, verify_sha256: bool,
                 backup_before_overwrite: bool, temp_suffix: str, backup_manager: BackupManager):
        self.logger = logger
        self.dry_run = dry_run
        self.tolerance = tolerance
        self.verify_sha256 = verify_sha256
        self.backup_before_overwrite = backup_before_overwrite
        self.temp_suffix = temp_suffix
        self.backup_manager = backup_manager

    @staticmethod
    def _backup_location_name(storage_name: str) -> str:
        names = {
            "Windows": "windows",
            "SteamOS": "steamos",
            "общее хранилище": "storage",
        }
        return names.get(storage_name, "storage")

    def sync_game(self, game_id: str, game_name: str, left: Transport, right: Transport,
                  previous_paths: set[str] | None = None, delete_missing_files: bool = False,
                  left_name: str = "локальное хранилище",
                  right_name: str = "общее хранилище") -> SyncStats:
        left_files = {p: i for p, i in left.scan().items() if not p.endswith(self.temp_suffix)}
        right_files = {p: i for p, i in right.scan().items() if not p.endswith(self.temp_suffix)}
        stats = SyncStats()

        if delete_missing_files and previous_paths:
            for path in sorted(previous_paths):
                left_has = path in left_files
                right_has = path in right_files
                if left_has == right_has:
                    continue
                existing = left if left_has else right
                existing_name = left_name if left_has else right_name
                missing_name = right_name if left_has else left_name
                backup_location = self._backup_location_name(existing_name)
                self.logger.warning(
                    "[%s] Файл удалён в %s. Удаление копии из %s: %s",
                    game_name, missing_name, existing_name, path,
                )
                if not self.dry_run:
                    try:
                        if self.backup_before_overwrite:
                            backup = self.backup_manager.backup_file(
                                existing, path, game_id, backup_location + "_deleted"
                            )
                            self.logger.info("Создана резервная копия: %s", backup)
                        existing.remove(path)
                    except Exception:
                        stats.failed += 1
                        self.logger.exception("[%s] Не удалось удалить %s", game_name, path)
                        continue
                stats.deleted += 1
            left_files = {p: i for p, i in left.scan().items() if not p.endswith(self.temp_suffix)}
            right_files = {p: i for p, i in right.scan().items() if not p.endswith(self.temp_suffix)}

        plan = build_plan(left_files, right_files, self.tolerance)
        for action in plan:
            if action.action == ActionType.NONE:
                stats.skipped += 1
                continue

            if action.action == ActionType.COPY_LEFT_TO_RIGHT:
                source_name, destination_name = left_name, right_name
            else:
                source_name, destination_name = right_name, left_name

            if action.destination is None:
                reason = f"Файл есть только в {source_name}."
            else:
                reason = f"Версия в {source_name} новее."

            self.logger.info(
                "[%s] %s — %s Копирование: %s → %s",
                game_name, action.relative_path, reason, source_name, destination_name,
            )
            if self.dry_run:
                stats.copied += 1
                continue

            try:
                destination_backup_name = self._backup_location_name(destination_name)
                if action.action == ActionType.COPY_LEFT_TO_RIGHT:
                    self._copy(left, right, action, game_id, destination_backup_name)
                else:
                    self._copy(right, left, action, game_id, destination_backup_name)
                stats.copied += 1
            except Exception:
                stats.failed += 1
                self.logger.exception("[%s] Ошибка синхронизации файла %s", game_name, action.relative_path)

        if not self.dry_run and stats.failed == 0:
            stats.final_paths = set(left.scan()) | set(right.scan())
        else:
            stats.final_paths = set(left_files) | set(right_files)
        return stats

    def _copy(self, source: Transport, destination: Transport, action: SyncAction,
              game_id: str, destination_backup_name: str) -> None:
        path = action.relative_path
        temp_path = path + self.temp_suffix
        destination.make_parent_dirs(path)
        destination.remove(temp_path)

        if destination.exists(path) and self.backup_before_overwrite:
            backup = self.backup_manager.backup_file(
                destination, path, game_id, destination_backup_name
            )
            self.logger.info("Создана резервная копия: %s", backup)

        try:
            with source.open_read(path) as src, destination.open_write(temp_path) as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            if self.verify_sha256:
                source_hash = sha256_file(source, path)
                temp_hash = sha256_file(destination, temp_path)
                if source_hash != temp_hash:
                    raise IOError("SHA256 временного файла не совпадает с источником")
            destination.replace(temp_path, path)
            if action.source is not None:
                destination.set_mtime(path, action.source.mtime)
        except Exception:
            destination.remove(temp_path)
            raise
