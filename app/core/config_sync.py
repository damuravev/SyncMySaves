from __future__ import annotations

import shutil
from pathlib import Path

from .local_transport import LocalTransport
from .transport import Transport
from .verifier import sha256_file
from .config_history import archive_config, archive_legacy_config_backups, cleanup_config_history
from .retention import DEFAULT_RETENTION_DAYS


def sync_common_config(config_path: Path, shared: Transport, remote_name: str,
                       tolerance: float, dry_run: bool, logger,
                       retention_days: int = DEFAULT_RETENTION_DAYS) -> str:
    """Synchronize the common config with shared storage; return upload/download/none."""
    if not dry_run:
        archive_legacy_config_backups(config_path)
        cleanup_config_history(config_path, retention_days)
    local = LocalTransport(config_path.parent)
    local_name = config_path.name
    local_info = local.scan().get(local_name)
    remote_info = shared.scan().get(remote_name)
    if local_info is None:
        raise FileNotFoundError(config_path)

    if remote_info is None or local_info.mtime - remote_info.mtime > tolerance:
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
    temporary = destination_name + ".savesync.tmp"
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
