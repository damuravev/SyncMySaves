from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from core.backup import BackupManager
from core.config import PLATFORMS, load_config, pin_legacy_device_settings, resolve_from_config
from core.config_history import archive_legacy_config_backups, cleanup_config_history
from core.config_sync import sync_common_config
from core.errors import SaveSyncError, TransportError
from core.file_filter import FileSelector
from core.lock import SingleInstanceLock
from core.layout import prepare_layout
from core.logger import setup_logging
from core.notifications import NotificationManager
from core.progress import ProgressWriter
from core.retention import backup_retention_days
from core.sftp_client import connect_sftp
from core.sync_engine import SyncEngine
from core.state import StateStore
from core.transport_factory import (create_comparison_cache, create_game_transports, create_shared_transport,
                                    game_local_path, game_state_scope)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Синхронизация сохранений между устройствами через общее хранилище")
    parser.add_argument("--config", default=None, help="Путь к YAML-конфигу (по умолчанию config/config.yaml)")
    parser.add_argument("--device-config", default=None, help="Путь к локальному конфигу устройства (по умолчанию device.yaml рядом)")
    parser.add_argument("--dry-run", action="store_true", help="Только показать план без изменений")
    parser.add_argument("--config-sync-only", action="store_true", help="Синхронизировать только общий config.yaml и завершиться")
    parser.add_argument("--test-notification", action="store_true", help="Показать тестовое системное уведомление и завершиться")
    parser.add_argument("--result-file", help=argparse.SUPPRESS)
    parser.add_argument("--progress-file", help=argparse.SUPPRESS)
    parser.add_argument("--ui-mode", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def write_result(path: str | None, status: str, title: str, message: str) -> None:
    if not path:
        return
    try:
        Path(path).write_text(
            json.dumps({"status": status, "title": title, "message": message}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def describe_config_sync(direction: str, dry_run: bool) -> str:
    if direction == "none":
        return "Общий config.yaml уже совпадает на устройстве и в хранилище."
    if direction == "upload":
        action = "будет отправлен" if dry_run else "отправлен"
        return f"Локальный config.yaml {action} в общее хранилище."
    action = "будет загружен" if dry_run else "загружен"
    return f"Более новый config.yaml из общего хранилища {action} на устройство."


def main() -> int:
    args = parse_args()
    try:
        config = load_config(args.config or prepare_layout(), args.device_config)
    except Exception as exc:
        message = f"Ошибка загрузки конфига: {exc}"
        print(message, file=sys.stderr)
        write_result(args.result_file, "error", "Ошибка конфигурации", message)
        return 1

    log_cfg = config.section("logging")
    log_dir = resolve_from_config(config, str(log_cfg.get("directory", "./logs")))
    logger = setup_logging(
        log_dir,
        str(log_cfg.get("level", "INFO")),
        int(log_cfg.get("max_bytes", 1048576)),
        int(log_cfg.get("backup_count", 5)),
        int(log_cfg.get("retention_days", 14)),
    )
    notifications = NotificationManager({} if args.ui_mode else config.section("notifications"), logger)
    progress = ProgressWriter(args.progress_file)

    if args.test_notification:
        notifications.send("success", "SaveSync", "Тестовое уведомление работает.", force=True)
        logger.info("Отправлено тестовое системное уведомление")
        write_result(args.result_file, "success", "SaveSync", "Тестовое уведомление отправлено.")
        return 0

    runtime = config.section("runtime")
    lock_path = resolve_from_config(config, str(runtime.get("lock_file", ".savesync.lock")))
    sftp_ssh = None
    sftp_client = None

    try:
        with SingleInstanceLock(lock_path):
            if not (config.dry_run or args.dry_run):
                config = pin_legacy_device_settings(config)
            logger.info("SaveSync стартовал. platform=%s storage=%s dry_run=%s", config.platform, config.storage_mode, config.dry_run or args.dry_run)
            if config.storage_mode == "local" and not Path(config.local_sync_root).is_dir():
                raise TransportError(f"Общая папка недоступна: {config.local_sync_root}. Проверьте подключение диска и путь в device.yaml.")
            if config.storage_mode == "sftp":
                sftp_ssh, sftp_client = connect_sftp(config.section("sftp"), logger)

            config_sync = config.section("config_sync")
            config_sync_enabled = bool(config_sync.get("enabled", False))
            if args.config_sync_only and not config_sync_enabled:
                raise SaveSyncError("Включите config_sync.enabled: true в общем config.yaml.")
            config_direction = "none"
            if config_sync_enabled:
                if config.device_config_path is None:
                    raise SaveSyncError("Для config_sync нужен отдельный device.yaml, чтобы роль и секреты не синхронизировались.")
                common_sftp = config.common_raw.get("sftp", {}) or {}
                if isinstance(common_sftp, dict) and common_sftp.get("auth"):
                    raise SaveSyncError("Перенесите sftp.auth из общего config.yaml в локальный device.yaml перед включением config_sync.")
                local_name = PLATFORMS[config.platform]
                progress({
                    "phase": "config", "game": "Общий config.yaml",
                    "direction": f"{local_name} ↔ общее хранилище",
                    "message": "Сравнение общего конфига…",
                })
                shared_config = create_shared_transport(config, sftp_client, str(config_sync.get("directory", ".savesync")))
                try:
                    config_direction = sync_common_config(
                        config.config_path, shared_config, str(config_sync.get("filename", "config.yaml")),
                        float(config.section("sync").get("mtime_tolerance_seconds", 2)),
                        config.dry_run or args.dry_run, logger,
                        retention_days=backup_retention_days(config.raw),
                    )
                finally:
                    if config.storage_mode == "local":
                        shared_config.close()
                if config_direction == "download" and not (config.dry_run or args.dry_run):
                    previous_mode = config.storage_mode
                    config = load_config(config.config_path, args.device_config)
                    if config.storage_mode != previous_mode:
                        raise SaveSyncError("Общий конфиг изменил storage.mode; перезапустите SaveSync.")

            backup_cfg = config.section("backup")
            retention_days = backup_retention_days(config.raw)
            backup = BackupManager(
                resolve_from_config(config, str(backup_cfg.get("directory", "./backups"))),
                retention_days,
            )
            if not (config.dry_run or args.dry_run):
                archive_legacy_config_backups(config.config_path)
                cleanup_config_history(config.config_path, retention_days)
                backup.cleanup()

            if args.config_sync_only:
                message = describe_config_sync(config_direction, config.dry_run or args.dry_run)
                logger.info(message)
                print(message)
                write_result(args.result_file, "success", "Проверка общего конфига завершена", message)
                return 0

            runtime = config.section("runtime")
            sync_cfg = config.section("sync")
            state = StateStore(resolve_from_config(config, str(runtime.get("state_directory", "./state"))))
            engine = SyncEngine(
                logger=logger,
                dry_run=config.dry_run or args.dry_run,
                tolerance=float(sync_cfg.get("mtime_tolerance_seconds", 2)),
                verify_sha256=bool(sync_cfg.get("verify_sha256", True)),
                backup_before_overwrite=bool(sync_cfg.get("backup_before_overwrite", True)),
                temp_suffix=str(sync_cfg.get("temp_suffix", ".savesync.tmp")),
                backup_manager=backup,
                progress_callback=progress,
            )

            total_copied = total_failed = 0
            skipped_games = len(config.skipped_games)
            for game_id, reason in config.skipped_games:
                logger.info("Игра %s пропущена: %s", game_id, reason)
            available_games = []
            for game in config.games:
                if not game_local_path(config, game).is_dir():
                    skipped_games += 1
                    logger.warning("Игра %s пропущена: локальная папка отсутствует (%s). Создайте сохранение в игре или выберите путь через add_game.",
                                   game.name, game.local_path)
                    continue
                available_games.append(game)
            for game_index, game in enumerate(available_games, 1):
                progress.set_game(game_index, len(available_games))
                logger.info("Игра: %s (%s)", game.name, game.game_id)
                left, right = create_game_transports(config, game, sftp_client)
                try:
                    scope = game_state_scope(config, game)
                    previous_paths = state.load_paths(scope, game.game_id)
                    if config.storage_mode == "local" and previous_paths and not Path(config.local_sync_root, game.game_id).is_dir():
                        logger.error("Игра %s: папка в общем хранилище недоступна; синхронизация остановлена без изменений.", game.name)
                        total_failed += 1
                        continue
                    local_name = PLATFORMS[config.platform]
                    stats = engine.sync_game(
                        game.game_id, game.name, left, right,
                        previous_paths=previous_paths,
                        delete_missing_files=bool(sync_cfg.get("delete_missing_files", False)),
                        left_name=local_name,
                        right_name="общее хранилище",
                        selector=FileSelector.from_config(game.filters),
                        comparison_cache=(create_comparison_cache(config, game, state.directory)
                                          if bool(sync_cfg.get("cache_comparisons", True)) else None),
                    )
                    total_copied += stats.copied
                    total_failed += stats.failed
                    if stats.failed == 0 and not (config.dry_run or args.dry_run) and stats.final_paths is not None:
                        state.save_paths(scope, game.game_id, stats.final_paths)
                finally:
                    left.close()
                    # Общий SFTP-клиент закрывается ниже.
                    if config.storage_mode == "local":
                        right.close()

            if total_failed:
                notifications.send("warning", "SaveSync", f"Завершено с ошибками: {total_failed}; обновлено: {total_copied}")
                logger.warning("Завершено с ошибками: %s; обновлено: %s", total_failed, total_copied)
                write_result(args.result_file, "warning", "Синхронизация завершена с ошибками", f"Ошибок: {total_failed}. Обновлено файлов: {total_copied}.")
                return 2

            message = f"Обновлено файлов: {total_copied}. Пропущено игр: {skipped_games}."
            if not available_games:
                message += " Нет доступных игр на этом устройстве. Подключите игру через add_game или проверьте локальные пути."
            notifications.send("success", "SaveSync", message)
            logger.info("Синхронизация завершена. %s", message)
            write_result(args.result_file, "success", "Синхронизация завершена", message)
            return 0

    except TransportError as exc:
        logger.error("%s", exc)
        notifications.send("warning", "SaveSync", str(exc))
        write_result(args.result_file, "warning", "Не удалось подключиться", str(exc))
        return 3
    except SaveSyncError as exc:
        logger.error("%s", exc)
        notifications.send("error", "SaveSync", str(exc))
        write_result(args.result_file, "error", "Ошибка SaveSync", str(exc))
        return 1
    except Exception as exc:
        logger.exception("Критическая ошибка")
        notifications.send("error", "SaveSync", str(exc))
        write_result(args.result_file, "error", "Критическая ошибка", str(exc))
        return 1
    finally:
        if sftp_client is not None:
            try:
                sftp_client.close()
            except Exception:
                pass
        if sftp_ssh is not None:
            sftp_ssh.close()


if __name__ == "__main__":
    sys.exit(main())
