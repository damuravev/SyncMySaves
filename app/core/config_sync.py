from __future__ import annotations

import shutil
from pathlib import Path

from .local_transport import LocalTransport
from .transport import Transport
from .verifier import sha256_file
from .config_history import archive_config, archive_legacy_config_backups, cleanup_config_history
from .retention import DEFAULT_RETENTION_DAYS
from .config import PLATFORMS, load_config, retain_migrated_policies, sanitize_common_config
from .errors import SyncMySavesError, TransportError
from .retention import backup_retention_days
from .transport_factory import create_shared_transport


def exchange_catalogue(config, sftp_client, logger, dry_run=False, progress=None, required=False):
    """Exchange only the catalogue; retain this device's settings on reload."""
    settings = config.section("config_sync")
    if not bool(settings.get("enabled", False)):
        if required:
            raise SyncMySavesError("Синхронизация общего каталога отключена в config/config.yaml.")
        return config, "none"
    from .brand_migration import check_server_barrier, require_current_brand
    require_current_brand(config.common_raw, config.device_raw)
    migrated_server = check_server_barrier(config, sftp_client)
    from .brand_migration import RECEIPT, storage_identity
    first_contact = migrated_server and not (config.config_dir / RECEIPT).exists()
    if config.device_config_path is None:
        raise SyncMySavesError("Для общего каталога нужен локальный device.yaml. Запустите установщик.")
    common_sftp = config.common_raw.get("sftp", {}) or {}
    if isinstance(common_sftp, dict) and common_sftp.get("auth"):
        raise SyncMySavesError("Перенесите sftp.auth из общего config.yaml в локальный device.yaml.")
    if config.storage_mode == "local" and not Path(config.local_sync_root).is_dir():
        raise TransportError(f"Общая папка недоступна: {config.local_sync_root}. Проверьте подключение диска.")
    if progress:
        progress({"phase": "config", "game": "Каталог игр",
                  "direction": f"{PLATFORMS[config.platform]} ↔ общее хранилище",
                  "message": "Получение каталога игр…"})
    shared = create_shared_transport(config, sftp_client, str(settings.get("directory", ".syncmysaves")))
    try:
        direction = sync_common_config(config.config_path, shared, str(settings.get("filename", "config.yaml")),
                                       float(config.section("sync").get("mtime_tolerance_seconds", 2)),
                                       dry_run, logger, retention_days=backup_retention_days(config.raw),
                                       prefer_remote=first_contact)
    finally:
        if config.storage_mode == "local":
            shared.close()
    migrated = retain_migrated_policies(config) if not dry_run else False
    if direction == "download" and not dry_run:
        previous_mode = config.storage_mode
        previous_endpoint = tuple(config.section("sftp").get(key, default)
                                  for key, default in (("host", ""), ("port", 22), ("username", "")))
        # The server may still carry a catalogue from a release which shared
        # connection paths. Never import another device's root into this one.
        sanitize_common_config(config.config_path, config.device_config_path)
        config = load_config(config.config_path, config.device_config_path)
        require_current_brand(config.common_raw, config.device_raw)
        if config.storage_mode != previous_mode:
            raise SyncMySavesError("Изменился способ подключения к хранилищу. Повторите запуск.")
        endpoint = tuple(config.section("sftp").get(key, default)
                         for key, default in (("host", ""), ("port", 22), ("username", "")))
        if config.storage_mode == "sftp" and endpoint != previous_endpoint:
            raise SyncMySavesError("В общем конфиге изменились адрес, порт или пользователь SSH. "
                                "Повторите запуск для подключения с новыми параметрами.")
    elif migrated:
        config = load_config(config.config_path, config.device_config_path)
    if first_contact and not dry_run:
        import json
        from .credentials import write_private
        write_private(config.config_dir / RECEIPT,
                      json.dumps({"status": "complete", "storage": storage_identity(config),
                                  "preserve_legacy_data": False}, ensure_ascii=False))
    return config, direction


def sync_common_config(config_path: Path, shared: Transport, remote_name: str,
                       tolerance: float, dry_run: bool, logger,
                       retention_days: int = DEFAULT_RETENTION_DAYS, *, prefer_remote: bool = False) -> str:
    """Synchronize the common config with shared storage; return upload/download/none."""
    if not dry_run:
        archive_legacy_config_backups(config_path)
        cleanup_config_history(config_path, retention_days)
    local = LocalTransport(config_path.parent)
    local_name = config_path.name
    local_info = local.file_info(local_name)
    remote_info = shared.file_info(remote_name)
    if local_info is None:
        raise FileNotFoundError(config_path)

    if prefer_remote:
        if remote_info is None:
            raise SyncMySavesError("В перенесённом хранилище отсутствует общий конфиг. Публикация остановлена.")
        source, source_name, destination, destination_name = shared, remote_name, local, local_name
        direction = "download"
    elif remote_info is None or local_info.mtime - remote_info.mtime > tolerance:
        source, source_name, destination, destination_name = local, local_name, shared, remote_name
        direction = "upload"
    elif remote_info.mtime - local_info.mtime > tolerance:
        source, source_name, destination, destination_name = shared, remote_name, local, local_name
        direction = "download"
    else:
        if local_info.size == remote_info.size and sha256_file(local, local_name) == sha256_file(shared, remote_name):
            return "none"
        if local_info.mtime >= remote_info.mtime:
            source, source_name, destination, destination_name = local, local_name, shared, remote_name
            direction = "upload"
        else:
            source, source_name, destination, destination_name = shared, remote_name, local, local_name
            direction = "download"

    logger.info("Синхронизация общего конфига: %s", "устройство → хранилище" if direction == "upload" else "хранилище → устройство")
    if dry_run:
        return direction
    if direction == "download":
        archive_config(config_path)
    temporary = destination_name + ".syncmysaves.tmp"
    destination.remove(temporary)
    try:
        with source.open_read(source_name) as src, destination.open_write(temporary) as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        destination.replace(temporary, destination_name)
        source_stat = local_info if direction == "upload" else remote_info
        destination.set_mtime(destination_name, source_stat.mtime)
    except Exception:
        destination.remove(temporary)
        raise
    return direction
