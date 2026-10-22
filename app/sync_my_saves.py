from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from core.backup import BackupManager
from core.cli import ArgumentParser
from core.config import PLATFORMS, load_config, pin_legacy_device_settings, resolve_from_config
from core.config_history import archive_legacy_config_backups, cleanup_config_history
from core.config_sync import exchange_catalogue
from core.console import wait_on_exit
from core.errors import SyncMySavesError, TransportError
from core.file_filter import FileSelector
from core.lock import SingleInstanceLock
from core.layout import ROOT, prepare_layout
from core.logger import setup_logging
from core.notifications import NotificationManager
from core.progress import ProgressWriter
from core.retention import backup_retention_days
from core.sftp_client import connect_sftp
from core.sync_engine import SyncEngine
from core.state import StateStore
from core.transport_factory import (create_comparison_cache, create_game_transports,
                                    game_local_path, game_state_scope)


def parse_args(arguments=None) -> argparse.Namespace:
    parser = ArgumentParser(description="Синхронизация сохранений между устройствами через общее хранилище")
    parser.add_argument("--config", default=None, help="Путь к YAML-конфигу (по умолчанию config/config.yaml)")
    parser.add_argument("--device-config", default=None, help="Путь к локальному конфигу устройства (по умолчанию device.yaml рядом)")
    parser.add_argument("--dry-run", action="store_true", help="Только показать план без изменений")
    parser.add_argument("--config-sync-only", action="store_true", help="Синхронизировать только общий config.yaml и завершиться")
    parser.add_argument("--test-notification", action="store_true", help="Показать тестовое системное уведомление и завершиться")
    migration = parser.add_mutually_exclusive_group()
    migration.add_argument("--migration-check", action="store_true", help="Проверить переход с SaveSync без изменения данных")
    migration.add_argument("--migrate-from-savesync", action="store_true", help="Принять проверенный серверный конфиг при переходе с SaveSync")
    parser.add_argument("--result-file", help=argparse.SUPPRESS)
    parser.add_argument("--progress-file", help=argparse.SUPPRESS)
    parser.add_argument("--ui-mode", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(arguments)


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


def configure_logging(config):
    settings = config.section("logging")
    return setup_logging(
        resolve_from_config(config, str(settings.get("directory", "./logs"))),
        str(settings.get("level", "INFO")),
        int(settings.get("max_bytes", 1048576)),
        int(settings.get("backup_count", 5)),
        int(settings.get("retention_days", 14)),
    )


def error_notification_message(config, message: str, *, ui_mode: bool = False) -> str:
    if ui_mode:
        return message
    try:
        # Read the same final profile as the launcher, including a catalogue
        # downloaded just before an endpoint-change error.
        current = load_config(config.config_path, config.device_config_path)
        if wait_on_exit(current.raw):
            return message
    except Exception:
        return message
    logfile = resolve_from_config(config, str(config.section("logging").get("directory", "./logs"))) / "syncmysaves.log"
    return f"{message}\nПодробности — в журнале: {logfile}"


def main() -> int:
    args = parse_args()
    config_path = ROOT / "config/config.yaml"
    if args.migration_check or args.migrate_from_savesync:
        try:
            if args.dry_run or args.config_sync_only or args.test_notification:
                raise ValueError("Проверка и переход запускаются отдельно от других режимов.")
            from core.brand_migration import run_migration
            run_migration(Path(args.config).expanduser().resolve() if args.config else config_path,
                          args.device_config, apply=args.migrate_from_savesync)
            return 0
        except Exception as exc:
            print(f"Переход остановлен: {exc}", file=sys.stderr)
            return 1
    try:
        config_path = Path(args.config).expanduser().resolve() if args.config else prepare_layout()
        from core.connection_setup import ensure_connection_setup
        ensure_connection_setup(config_path, args.device_config,
                                allow_prompt=not (args.ui_mode or args.dry_run or args.test_notification))
        config = load_config(config_path, args.device_config)
        log_cfg = config.section("logging")
        logger = configure_logging(config)
    except Exception as exc:
        message = f"Ошибка загрузки конфига: {exc}"
        print(message, file=sys.stderr)
        write_result(args.result_file, "error", "Ошибка конфигурации", message)
        # A setup/history failure can happen before the normal logger exists.
        # If the profile is still readable, retain that error and notify using
        # this device's preferences before a quiet launcher closes.
        try:
            config = load_config(config_path, args.device_config)
            logger = configure_logging(config)
            logger.error("%s", message)
            notifications = NotificationManager({} if args.ui_mode else config.section("notifications"), logger)
            notifications.send("error", "SyncMySaves", error_notification_message(config, message, ui_mode=args.ui_mode))
        except Exception:
            pass
        return 1

    notifications = NotificationManager({} if args.ui_mode else config.section("notifications"), logger)
    progress = ProgressWriter(args.progress_file)

    if args.test_notification:
        notifications.send("success", "SyncMySaves", "Тестовое уведомление работает.", force=True)
        logger.info("Отправлено тестовое системное уведомление")
        write_result(args.result_file, "success", "SyncMySaves", "Тестовое уведомление отправлено.")
        return 0

    runtime = config.section("runtime")
    lock_path = resolve_from_config(config, str(runtime.get("lock_file", ".syncmysaves.lock")))
    sftp_ssh = None
    sftp_client = None

    try:
        with SingleInstanceLock(lock_path):
            if not (config.dry_run or args.dry_run):
                config = pin_legacy_device_settings(config)
            logger.info("SyncMySaves запущен. ОС: %s. Хранилище: %s. Пробный запуск: %s.",
                        PLATFORMS[config.platform], "общая папка" if config.storage_mode == "local" else "SSH (SFTP)",
                        "да" if config.dry_run or args.dry_run else "нет")
            if config.storage_mode == "local" and not Path(config.local_sync_root).is_dir():
                raise TransportError(f"Общая папка недоступна: {config.local_sync_root}. Проверьте подключение диска и путь в device.yaml.")
            if config.storage_mode == "sftp":
                sftp_ssh, sftp_client = connect_sftp(config.section("sftp"), logger)
            if not config.section("config_sync").get("enabled", False):
                from core.brand_migration import check_server_barrier
                check_server_barrier(config, sftp_client)

            config, config_direction = exchange_catalogue(
                config, sftp_client, logger, config.dry_run or args.dry_run,
                progress=progress, required=args.config_sync_only,
            )
            if config.section("logging") != log_cfg:
                logger = configure_logging(config)
                notifications.logger = logger

            backup_cfg = config.section("backup")
            retention_days = backup_retention_days(config.raw)
            backup = BackupManager(
                resolve_from_config(config, str(backup_cfg.get("directory", "./backups"))),
                retention_days,
            )
            if not (config.dry_run or args.dry_run):
                archive_legacy_config_backups(config.config_path)
                cleanup_config_history(config.config_path, retention_days)
                from core.brand_migration import protect_migration_archives
                if not protect_migration_archives(config.config_dir):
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
                temp_suffix=str(sync_cfg.get("temp_suffix", ".syncmysaves.tmp")),
                backup_manager=backup,
                progress_callback=progress,
            )

            total_copied = total_failed = updated_games = 0
            skipped_games = len(config.skipped_games)
            for game_id, reason in config.skipped_games:
                logger.info("Игра %s пропущена: %s", game_id, reason)
            available_games = []
            for game in config.games:
                if not game_local_path(config, game).is_dir():
                    skipped_games += 1
                    logger.warning("Игра %s пропущена: локальная папка отсутствует (%s). Создайте сохранение в игре или выберите путь через manage_games.",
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
                    if stats.copied or stats.deleted:
                        updated_games += 1
                    if stats.failed == 0 and not (config.dry_run or args.dry_run) and stats.final_paths is not None:
                        state.save_paths(scope, game.game_id, stats.final_paths)
                finally:
                    left.close()
                    # Общий SFTP-клиент закрывается ниже.
                    if config.storage_mode == "local":
                        right.close()

            if config.dry_run or args.dry_run:
                message = (f"Пробный запуск. Будет обновлено игр: {updated_games}. Пропущено: {skipped_games}. "
                           f"Будет обновлено файлов: {total_copied}.")
            else:
                message = (f"Обновлено игр: {updated_games}. Пропущено: {skipped_games}. "
                           f"Обновлено файлов: {total_copied}.")
            if total_failed:
                message += f" Ошибок: {total_failed}."
                notifications.send("warning", "SyncMySaves", error_notification_message(config, message, ui_mode=args.ui_mode))
                logger.warning("Синхронизация завершена с ошибками. %s", message)
                write_result(args.result_file, "warning", "Синхронизация завершена с ошибками", message)
                return 2

            if not available_games:
                message += " Нет доступных игр на этом устройстве. Подключите игру через manage_games или проверьте локальные пути."
            notifications.send("success", "SyncMySaves", message)
            logger.info("Синхронизация завершена. %s", message)
            write_result(args.result_file, "success", "Синхронизация завершена", message)
            return 0

    except TransportError as exc:
        logger.error("%s", exc)
        notifications.send("warning", "SyncMySaves", error_notification_message(config, str(exc), ui_mode=args.ui_mode))
        write_result(args.result_file, "warning", "Не удалось подключиться", str(exc))
        return 3
    except SyncMySavesError as exc:
        logger.error("%s", exc)
        notifications.send("error", "SyncMySaves", error_notification_message(config, str(exc), ui_mode=args.ui_mode))
        write_result(args.result_file, "error", "Ошибка SyncMySaves", str(exc))
        return 1
    except Exception as exc:
        logger.exception("Критическая ошибка")
        notifications.send("error", "SyncMySaves", error_notification_message(config, str(exc), ui_mode=args.ui_mode))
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
