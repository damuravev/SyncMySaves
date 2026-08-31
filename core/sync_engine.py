from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any

from .backup import BackupManager
from .comparator import build_plan
from .file_filter import FileSelector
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
                 backup_before_overwrite: bool, temp_suffix: str, backup_manager: BackupManager,
                 progress_callback: Callable[[dict[str, Any]], None] | None = None):
        self.logger = logger
        self.dry_run = dry_run
        self.tolerance = tolerance
        self.verify_sha256 = verify_sha256
        self.backup_before_overwrite = backup_before_overwrite
        self.temp_suffix = temp_suffix
        self.backup_manager = backup_manager
        self.progress_callback = progress_callback or (lambda event: None)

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
                  right_name: str = "общее хранилище",
                  selector: FileSelector | None = None) -> SyncStats:
        selector = selector or FileSelector()
        eligible = lambda p: not p.endswith(self.temp_suffix) and selector.allows(p)
        self.progress_callback({
            "phase": "scan", "game": game_name,
            "source_name": left_name, "destination_name": right_name,
            "direction": f"{left_name} ↔ {right_name}",
            "message": "Сканирование и сравнение файлов…",
        })
        left_files = {p: i for p, i in left.scan().items() if eligible(p)}
        right_files = {p: i for p, i in right.scan().items() if eligible(p)}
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
                self.progress_callback({
                    "phase": "delete", "game": game_name, "path": path,
                    "source_name": existing_name, "destination_name": missing_name,
                    "direction": f"Удаление из {existing_name}",
                    "message": f"Файл был удалён в {missing_name}; удаляется оставшаяся копия…",
                })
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
            left_files = {p: i for p, i in left.scan().items() if eligible(p)}
            right_files = {p: i for p, i in right.scan().items() if eligible(p)}

        plan = build_plan(left_files, right_files, self.tolerance)
        work = [action for action in plan if action.action != ActionType.NONE]
        total_bytes = sum(action.source.size for action in work if action.source is not None)
        done = 0
        self.progress_callback({
            "phase": "copy", "game": game_name, "files_done": 0,
            "files_total": len(work), "game_bytes_done": 0, "game_bytes_total": total_bytes,
            "direction": f"{left_name} ↔ {right_name}",
            "message": "План синхронизации построен…",
        })
        game_bytes_done = 0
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
                done += 1
                game_bytes_done += action.source.size if action.source else 0
                self.progress_callback({"phase": "copy", "game": game_name, "path": action.relative_path,
                                        "files_done": done, "files_total": len(work),
                                        "game_bytes_done": game_bytes_done, "game_bytes_total": total_bytes,
                                        "source_name": source_name, "destination_name": destination_name,
                                        "direction": f"{source_name} → {destination_name}",
                                        "message": "Dry run: файл был бы скопирован"})
                continue

            try:
                destination_backup_name = self._backup_location_name(destination_name)
                if action.action == ActionType.COPY_LEFT_TO_RIGHT:
                    self._copy(left, right, action, game_id, destination_backup_name, game_name,
                               done, len(work), game_bytes_done, total_bytes,
                               source_name, destination_name)
                else:
                    self._copy(right, left, action, game_id, destination_backup_name, game_name,
                               done, len(work), game_bytes_done, total_bytes,
                               source_name, destination_name)
                stats.copied += 1
            except Exception:
                stats.failed += 1
                self.logger.exception("[%s] Ошибка синхронизации файла %s", game_name, action.relative_path)
            done += 1
            game_bytes_done += action.source.size if action.source else 0
            self.progress_callback({"phase": "copy", "game": game_name, "path": action.relative_path,
                                    "files_done": done, "files_total": len(work),
                                    "game_bytes_done": game_bytes_done, "game_bytes_total": total_bytes,
                                    "source_name": source_name, "destination_name": destination_name,
                                    "direction": f"{source_name} → {destination_name}",
                                    "message": "Файл обработан"})

        if not self.dry_run and stats.failed == 0:
            stats.final_paths = {p for p in set(left.scan()) | set(right.scan()) if eligible(p)}
        else:
            stats.final_paths = set(left_files) | set(right_files)
        return stats

    def _copy(self, source: Transport, destination: Transport, action: SyncAction,
              game_id: str, destination_backup_name: str, game_name: str,
              files_done: int, files_total: int, game_bytes_done: int, game_bytes_total: int,
              source_name: str, destination_name: str) -> None:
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
            file_done = 0
            file_total = action.source.size if action.source is not None else 0
            with source.open_read(path) as src, destination.open_write(temp_path) as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
                    file_done += len(chunk)
                    self.progress_callback({
                        "phase": "copy", "game": game_name, "path": path,
                        "files_done": files_done, "files_total": files_total,
                        "file_bytes_done": file_done, "file_bytes_total": file_total,
                        "game_bytes_done": game_bytes_done + file_done,
                        "game_bytes_total": game_bytes_total, "bytes_delta": len(chunk),
                        "source_name": source_name, "destination_name": destination_name,
                        "direction": f"{source_name} → {destination_name}",
                        "message": "Передача файла…",
                    })
            if self.verify_sha256:
                self.progress_callback({
                    "phase": "verify", "game": game_name, "path": path,
                    "files_done": files_done, "files_total": files_total,
                    "file_bytes_done": file_done, "file_bytes_total": file_total,
                    "game_bytes_done": game_bytes_done + file_done,
                    "game_bytes_total": game_bytes_total,
                    "source_name": source_name, "destination_name": destination_name,
                    "direction": f"{source_name} → {destination_name}",
                    "message": "Проверка SHA256…",
                })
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
