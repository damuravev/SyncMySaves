from __future__ import annotations

from dataclasses import dataclass
import hashlib
import time
from typing import Callable, Any

from .backup import BackupManager, select_backup_files
from .comparator import build_plan
from .comparison_cache import ComparisonCache
from .directory_merge import plan_directory_merge
from .file_filter import FileSelector
from .models import ActionType, SyncAction
from .normalized_transport import NormalizedTransport, normalize_path
from .progress import scan_summary
from .transport import Transport
from .temporary_files import cleanup_temporary_files, temporary_target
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
            "Linux": "linux",
            "локальное хранилище": "local",
            "общее хранилище": "storage",
        }
        return names.get(storage_name, "storage")

    def _scan(self, transport: NormalizedTransport, game: str, side: str, side_index: int,
              stage: str = "initial"):
        started = time.monotonic()
        last_logged = None
        last_logged_kind = None
        latest = {}
        message = "Сканирование файлов…" if stage == "initial" else "Проверка итогового списка файлов…"

        def report(event):
            nonlocal last_logged, last_logged_kind
            now = time.monotonic()
            payload = {
                **event, "phase": "scan", "game": game, "scan_side": side,
                "scan_side_index": side_index, "scan_stage": stage,
                "scan_elapsed_seconds": now - started,
                "direction": f"Сканирование: {side}", "path": event.get("scan_path", ""),
                "message": event.get("message", message),
            }
            latest.update(payload)
            self.progress_callback(payload)
            kind = "Файл" if event.get("scan_entry_type") == "file" else "Папка"
            if last_logged is None or now - last_logged >= 1 or event.get("scan_complete") or kind != last_logged_kind:
                path = event.get("scan_path") or "корень игры"
                self.logger.info("[%s] %s %s (%s/2) · %s · %s: %s%s", game,
                                 "Сканирование" if stage == "initial" else "Итоговый обход", side, side_index,
                                 scan_summary(payload), kind, path,
                                 " · завершено" if event.get("scan_complete") else "")
                last_logged = now
                last_logged_kind = kind

        try:
            result = transport.scan(progress_callback=report)
        except Exception:
            self.logger.exception("[%s] Ошибка полного обхода %s (%s); синхронизация игры остановлена",
                                  game, side, "первичный" if stage == "initial" else "итоговый")
            self.progress_callback({**latest, "phase": "scan", "game": game, "scan_side": side,
                                    "scan_stage": stage, "scan_complete": False, "scan_error": True,
                                    "scan_elapsed_seconds": time.monotonic() - started,
                                    "message": "Ошибка полного сканирования; синхронизация игры остановлена"})
            raise
        self.logger.info("[%s] %s %s: полный обход за %.2f с", game,
                         "Сканирование" if stage == "initial" else "Итоговый обход", side,
                         time.monotonic() - started)
        return result

    def sync_game(self, game_id: str, game_name: str, left: Transport, right: Transport,
                  previous_paths: set[str] | None = None, delete_missing_files: bool = False,
                  left_name: str = "локальное хранилище",
                  right_name: str = "общее хранилище",
                  selector: FileSelector | None = None,
                  comparison_cache: ComparisonCache | None = None) -> SyncStats:
        selector = selector or FileSelector()
        # Interrupted uploads from existing installations remain service files.
        eligible = lambda p: temporary_target(p, self.temp_suffix) is None and selector.allows(p)
        left = NormalizedTransport(left, self.temp_suffix, left_name, comparison_cache, eligible)
        right = NormalizedTransport(right, self.temp_suffix, right_name, comparison_cache, eligible)
        previous_paths = {normalize_path(path) for path in previous_paths} if previous_paths else set()
        scan_started = time.monotonic()
        try:
            left_files = {p: i for p, i in self._scan(left, game_name, left_name, 1).items() if eligible(p)}
            right_files = {p: i for p, i in self._scan(right, game_name, right_name, 2).items() if eligible(p)}
        except Exception:
            self.logger.exception("[%s] Не удалось сопоставить файлы; синхронизация игры отменена", game_name)
            return SyncStats(failed=1)
        self.logger.info("[%s] Сканирование: %s и %s файлов за %.2f с", game_name,
                         len(left_files), len(right_files), time.monotonic() - scan_started)
        stats = SyncStats(final_paths=set(left_files) | set(right_files))
        if comparison_cache is not None:
            comparison_cache.prune(left_files, right_files)

        # Plan deletions without changing either side: snapshots must precede ALL writes.
        deletions = []
        deleted_paths = set()
        if delete_missing_files and previous_paths:
            for path in sorted(p for p in previous_paths if eligible(p)):
                left_has = path in left_files
                right_has = path in right_files
                if left_has == right_has:
                    continue
                deletions.append((path, left_has))
                deleted_paths.add(path)

        plan = build_plan(
            {p: i for p, i in left_files.items() if p not in deleted_paths},
            {p: i for p, i in right_files.items() if p not in deleted_paths},
            self.tolerance,
        )
        # Directory merges can change timestamps. Compare content before any overwrite,
        # independently of the optional verification of newly transferred files.
        try:
            for index, action in enumerate(plan):
                if (action.action == ActionType.NONE or action.source is None
                        or action.destination is None or action.source.size != action.destination.size):
                    continue
                path = action.relative_path
                cached = comparison_cache is not None and comparison_cache.matches(
                    path, left_files[path], right_files[path])
                if cached:
                    plan[index] = SyncAction(ActionType.NONE, path, "совпадение подтверждено кэшем",
                                             action.source, action.destination)
                    self.logger.info("[%s] %s — совпадение подтверждено кэшем, пропуск", game_name, path)
                    continue
                self.progress_callback({
                    "phase": "compare", "game": game_name, "path": action.relative_path,
                    "direction": f"{left_name} ↔ {right_name}",
                    "message": "Сравнение содержимого SHA256…",
                })
                self.logger.info("[%s] %s — сравнение содержимого (%s байт)", game_name, path, action.source.size)
                if sha256_file(left, action.relative_path) == sha256_file(right, action.relative_path):
                    if comparison_cache is not None:
                        comparison_cache.remember(path, left_files[path], right_files[path])
                    plan[index] = SyncAction(ActionType.NONE, action.relative_path,
                                             "содержимое совпадает", action.source, action.destination)
                    self.logger.info("[%s] %s — содержимое совпадает, пропуск", game_name, action.relative_path)
        except Exception:
            stats.failed += 1
            self.logger.exception("[%s] Не удалось сравнить содержимое; синхронизация игры отменена", game_name)
            return stats
        finally:
            if comparison_cache is not None and not self.dry_run:
                try:
                    comparison_cache.save()
                except OSError:
                    self.logger.warning("[%s] Не удалось сохранить кэш сравнений; следующий запуск повторит чтение", game_name)

        work = [action for action in plan if action.action != ActionType.NONE]
        try:
            merges = [merge for transport in (left, right)
                      if (merge := plan_directory_merge(transport, self.logger)) is not None]
        except Exception:
            stats.failed += 1
            stats.final_paths = None
            self.logger.exception("[%s] Не удалось проверить Unicode-дубли; синхронизация игры отменена", game_name)
            return stats
        if self.backup_before_overwrite and not self.dry_run:
            left_changes = {a.relative_path for a in work if a.action == ActionType.COPY_RIGHT_TO_LEFT}
            right_changes = {a.relative_path for a in work if a.action == ActionType.COPY_LEFT_TO_RIGHT}
            left_changes.update(path for path, left_has in deletions if left_has)
            right_changes.update(path for path, left_has in deletions if not left_has)
            left_backup_files = select_backup_files(left_files, left_changes)
            right_backup_files = select_backup_files(right_files, right_changes)
            left_backup_name = self._backup_location_name(left_name)
            right_backup_name = self._backup_location_name(right_name)
            if left_backup_name == right_backup_name:
                left_backup_name += "_left"
                right_backup_name += "_right"
            sides = {}
            if left_backup_files:
                sides[left_backup_name] = (left, left_backup_files)
            if right_backup_files:
                sides[right_backup_name] = (right, right_backup_files)
            if sides:
                self.progress_callback({
                    "phase": "backup", "game": game_name,
                    "direction": f"{left_name} ↔ {right_name}",
                    "message": "Резервирование затронутых папок сохранений…",
                })
                for side, (_, files) in sides.items():
                    self.logger.info("[%s] Бэкап %s: %s файлов, %s байт", game_name, side,
                                     len(files), sum(info.size for info in files.values()))
                try:
                    backup = self.backup_manager.backup_game(game_id, sides)
                    self.logger.info("Создана резервная копия затронутых сохранений: %s", backup)
                except Exception:
                    stats.failed += 1
                    self.logger.exception("[%s] Не удалось создать полный бэкап; синхронизация игры отменена", game_name)
                    return stats

        if merges:
            self.progress_callback({"phase": "backup", "game": game_name,
                                    "direction": f"{left_name} ↔ {right_name}",
                                    "message": ("Пробный запуск: объединение Unicode-дублей папок" if self.dry_run else
                                                "Резервирование и объединение Unicode-дублей папок…")})
            if not self.dry_run:
                try:
                    backup = self.backup_manager.backup_duplicates(
                        game_id, [merge.snapshot(merge.normalized.side) for merge in merges])
                    self.logger.info("[%s] Резервная копия Unicode-дублей: %s", game_name, backup)
                    for merge in merges:
                        merge.validate()
                    for merge in merges:
                        merge.apply(self.temp_suffix)
                        transport = merge.normalized
                        self._scan(transport, game_name, transport.side, 1 if transport is left else 2, "final")
                        self.logger.info("[%s] Объединены Unicode-дубли папок в %s: %s", game_name,
                                         transport.side, ", ".join(sorted(merge.roots)))
                except Exception:
                    stats.failed += 1
                    stats.final_paths = None
                    self.logger.exception("[%s] Не удалось объединить Unicode-дубли; синхронизация игры остановлена", game_name)
                    return stats
            else:
                for merge in merges:
                    self.logger.info("[%s] Пробный запуск: были бы объединены Unicode-дубли папок в %s: %s",
                                     game_name, merge.normalized.side, ", ".join(sorted(merge.roots)))

        for path, left_has in deletions:
            existing = left if left_has else right
            existing_name = left_name if left_has else right_name
            missing_name = right_name if left_has else left_name
            self.logger.warning(
                "[%s] Файл удалён в %s. Удаление копии из %s: %s",
                game_name, missing_name, existing_name, path,
            )
            self.progress_callback({
                "phase": "delete", "game": game_name, "path": path,
                "source_name": existing_name, "destination_name": missing_name,
                "direction": f"Удаление из {existing_name}",
                "message": ("Пробный запуск: файл был бы удалён" if self.dry_run else
                            f"Файл был удалён в {missing_name}; удаляется оставшаяся копия…"),
            })
            if not self.dry_run:
                try:
                    existing.remove(path)
                except Exception:
                    stats.failed += 1
                    self.logger.exception("[%s] Не удалось удалить %s", game_name, path)
                    continue
            stats.deleted += 1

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
                                        "message": "Пробный запуск: файл был бы скопирован"})
                continue

            try:
                if action.action == ActionType.COPY_LEFT_TO_RIGHT:
                    self._copy(left, right, action, game_name,
                               done, len(work), game_bytes_done, total_bytes,
                               source_name, destination_name)
                else:
                    self._copy(right, left, action, game_name,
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

        if delete_missing_files and stats.failed == 0:
            active_paths = (set(left_files) | set(right_files)) - deleted_paths
            try:
                cleanup_temporary_files(game_id, game_name, (left, right), active_paths,
                                        selector, self.temp_suffix, self.backup_manager,
                                        self.logger, self.dry_run)
            except Exception:
                stats.failed += 1
                self.logger.exception("[%s] Не удалось сохранить и очистить временные файлы; очистка папок отменена", game_name)

        if delete_missing_files and not self.dry_run and stats.failed == 0:
            for transport, side in ((left, left_name), (right, right_name)):
                try:
                    for path in transport.prune_empty_directories(active_paths):
                        self.logger.info("[%s] Удалена пустая папка в %s: %s", game_name, side, path)
                except Exception:
                    stats.failed += 1
                    self.logger.exception("[%s] Не удалось завершить очистку пустых папок в %s", game_name, side)

        if not self.dry_run and stats.failed == 0 and (stats.copied or stats.deleted):
            try:
                stats.final_paths = {p for p in set(self._scan(left, game_name, left_name, 1, "final")) |
                                     set(self._scan(right, game_name, right_name, 2, "final")) if eligible(p)}
            except Exception:
                stats.failed += 1
                stats.final_paths = None
                self.logger.exception("[%s] Итоговое сканирование не завершено; состояние файлов не сохранено", game_name)
        else:
            stats.final_paths = set(left_files) | set(right_files)
        return stats

    def _copy(self, source: NormalizedTransport, destination: NormalizedTransport, action: SyncAction,
              game_name: str,
              files_done: int, files_total: int, game_bytes_done: int, game_bytes_total: int,
              source_name: str, destination_name: str) -> None:
        path = action.relative_path
        temp_path = path + self.temp_suffix
        destination.prepare_destination(path, source)
        destination.make_parent_dirs(path)
        destination.remove(temp_path)

        try:
            file_done = 0
            file_total = action.source.size if action.source is not None else 0
            digest = hashlib.sha256() if self.verify_sha256 else None
            transfer_started = time.monotonic()
            self.progress_callback({
                "phase": "copy", "transfer_active": True, "game": game_name, "path": path,
                "files_done": files_done, "files_total": files_total,
                "file_bytes_done": 0, "file_bytes_total": file_total,
                "game_bytes_done": game_bytes_done, "game_bytes_total": game_bytes_total,
                "source_name": source_name, "destination_name": destination_name,
                "direction": f"{source_name} → {destination_name}", "message": "Передача файла…",
            })
            try:
                with source.open_read(path) as src, destination.open_write(temp_path) as dst:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                        file_done += len(chunk)
                        self.progress_callback({
                            "phase": "copy", "transfer_active": True, "game": game_name, "path": path,
                            "files_done": files_done, "files_total": files_total,
                            "file_bytes_done": file_done, "file_bytes_total": file_total,
                            "game_bytes_done": game_bytes_done + file_done,
                            "game_bytes_total": game_bytes_total, "bytes_delta": len(chunk),
                            "source_name": source_name, "destination_name": destination_name,
                            "direction": f"{source_name} → {destination_name}",
                            "message": "Передача файла…",
                        })
            finally:
                self.progress_callback({
                    "phase": "copy", "transfer_active": False, "game": game_name, "path": path,
                    "files_done": files_done, "files_total": files_total,
                    "file_bytes_done": file_done, "file_bytes_total": file_total,
                    "game_bytes_done": game_bytes_done + file_done, "game_bytes_total": game_bytes_total,
                    "source_name": source_name, "destination_name": destination_name,
                    "direction": f"{source_name} → {destination_name}",
                    "message": "Передача завершена; обработка файла…",
                })
            transfer_elapsed = max(time.monotonic() - transfer_started, 0.001)
            if action.source is not None and file_done != action.source.size:
                raise IOError(f"Размер источника изменился во время передачи: {path}")
            self.logger.info("[%s] Передано %s: %s байт за %.2f с (%.2f МиБ/с)", game_name,
                             path, file_done, transfer_elapsed, file_done / transfer_elapsed / 1024**2)
            if digest is not None:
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
                verify_started = time.monotonic()
                destination.verify_hash(temp_path, digest.hexdigest())
                self.logger.info("[%s] Проверка SHA256 %s: %.2f с", game_name, path,
                                 time.monotonic() - verify_started)
            if action.source is not None:
                destination.set_mtime(temp_path, action.source.mtime)
            destination.replace(temp_path, path)
        except Exception:
            try:
                destination.remove(temp_path)
            except Exception:
                self.logger.warning("[%s] Не удалось очистить временный файл %s", game_name,
                                    temp_path, exc_info=True)
            raise
