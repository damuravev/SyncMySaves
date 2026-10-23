from __future__ import annotations

import stat
from pathlib import Path

from .errors import ConfigError


DEFAULT_RETENTION_DAYS = 30


def is_link(path: Path) -> bool:
    """Include Windows junctions/reparse points on Python 3.10 and later."""
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & 0x400))


def backup_retention_days(settings: dict, device: dict | None = None) -> int:
    backup = settings.get("backup", {})
    if not isinstance(backup, dict):
        raise ConfigError("Раздел 'backup' должен быть YAML-объектом.")
    days = backup.get("retention_days", DEFAULT_RETENTION_DAYS)
    if device is not None:
        local = device.get("backup", {})
        if not isinstance(local, dict):
            raise ConfigError("Раздел 'backup' в device.yaml должен быть YAML-объектом.")
        days = local.get("retention_days", days)
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ConfigError("backup.retention_days должен быть целым числом не меньше 0.")
    return days
