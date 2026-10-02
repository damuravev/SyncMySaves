from __future__ import annotations

from .errors import ConfigError


DEFAULT_RETENTION_DAYS = 30


def backup_retention_days(settings: dict) -> int:
    backup = settings.get("backup", {})
    if not isinstance(backup, dict):
        raise ConfigError("Раздел 'backup' должен быть YAML-объектом.")
    days = backup.get("retention_days", DEFAULT_RETENTION_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ConfigError("backup.retention_days должен быть целым числом не меньше 0.")
    return days
