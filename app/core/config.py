from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import yaml

from .errors import ConfigError
from .file_filter import FileSelector
from .layout import managed_data_path
from .retention import backup_retention_days


@dataclass(frozen=True)
class GameConfig:
    game_id: str
    name: str
    windows_path: str
    steamos_path: str
    enabled: bool = True
    filters: dict[str, Any] | None = None


@dataclass(frozen=True)
class AppConfig:
    raw: dict[str, Any]
    common_raw: dict[str, Any]
    config_dir: Path
    platform: str
    storage_mode: str
    local_sync_root: str
    dry_run: bool
    games: tuple[GameConfig, ...]
    config_path: Path
    device_config_path: Path | None

    def section(self, name: str) -> dict[str, Any]:
        value = self.raw.get(name, {})
        return value if isinstance(value, dict) else {}


def _require_mapping(data: Any, name: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError(f"Раздел '{name}' должен быть YAML-объектом.")
    return data


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(path: str | Path, device_path: str | Path | None = None) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"Конфиг не найден: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Ошибка YAML: {exc}") from exc

    raw = _require_mapping(raw, "root")
    common_raw = raw
    resolved_device_path: Path | None = None
    if device_path is not None:
        candidate = Path(device_path).expanduser()
        resolved_device_path = candidate if candidate.is_absolute() else (config_path.parent / candidate)
    else:
        candidate = config_path.with_name("device.yaml")
        if candidate.is_file():
            resolved_device_path = candidate

    if resolved_device_path is not None:
        resolved_device_path = resolved_device_path.resolve()
        if not resolved_device_path.is_file():
            raise ConfigError(f"Локальный конфиг устройства не найден: {resolved_device_path}")
        try:
            device_raw = yaml.safe_load(resolved_device_path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"Ошибка YAML в локальном конфиге: {exc}") from exc
        raw = _deep_merge(raw, _require_mapping(device_raw, "device root"))
    backup_retention_days(raw)
    runtime = _require_mapping(raw.get("runtime", {}), "runtime")
    platform_name = str(runtime.get("platform", "")).strip().lower()
    if platform_name not in {"windows", "steamos"}:
        raise ConfigError("runtime.platform должен быть 'windows' или 'steamos'.")
    storage = _require_mapping(raw.get("storage", {}), "storage")
    legacy_mode = "local" if platform_name == "windows" else "sftp"
    storage_mode = str(storage.get("mode", legacy_mode)).strip().lower()
    if storage_mode not in {"local", "sftp"}:
        raise ConfigError("storage.mode должен быть 'local' или 'sftp'.")

    games_raw = _require_mapping(raw.get("games", {}), "games")
    games: list[GameConfig] = []
    for game_id, item in games_raw.items():
        item = _require_mapping(item, f"games.{game_id}")
        if not bool(item.get("enabled", True)):
            continue
        windows_path = str(item.get("windows", "")).strip()
        steamos_path = str(item.get("steamos", "")).strip()
        active_path = windows_path if platform_name == "windows" else steamos_path
        if not active_path:
            raise ConfigError(
                f"У игры '{game_id}' должен быть заполнен путь для текущей платформы: {platform_name}."
            )
        filters = _require_mapping(item.get("filters", {}), f"games.{game_id}.filters")
        try:
            FileSelector.from_config(filters)
        except (ValueError, TypeError, re.error) as exc:
            raise ConfigError(f"Некорректные фильтры games.{game_id}: {exc}") from exc
        games.append(GameConfig(
            game_id=str(game_id),
            name=str(item.get("name", game_id)),
            windows_path=windows_path,
            steamos_path=steamos_path,
            enabled=True,
            filters=filters,
        ))

    if not games:
        raise ConfigError("В конфиге нет включенных игр.")

    paths = _require_mapping(raw.get("paths", {}), "paths")
    common_paths = common_raw.get("paths", {}) or {}
    legacy_root = common_paths.get("windows_sync_root", "") if isinstance(common_paths, dict) else ""
    local_sync_root = str(legacy_root or paths.get("local_sync_root", paths.get("windows_sync_root", ""))).strip()
    if storage_mode == "local" and not str(local_sync_root).strip():
        raise ConfigError("paths.local_sync_root (или старый paths.windows_sync_root) обязателен для local.")
    if storage_mode == "sftp":
        if not str(paths.get("sftp_sync_root", "")).strip():
            raise ConfigError("paths.sftp_sync_root обязателен для storage.mode=sftp.")
        sftp = _require_mapping(raw.get("sftp", {}), "sftp")
        if type(sftp.get("scan_channels", 1)) is not int or sftp.get("scan_channels", 1) not in (1, 2, 4, 8):
            raise ConfigError("sftp.scan_channels должен быть 1, 2, 4 или 8.")
        try:
            scan_timeout = float(sftp.get("scan_timeout_seconds", 30))
        except (TypeError, ValueError) as exc:
            raise ConfigError("sftp.scan_timeout_seconds должен быть положительным числом.") from exc
        if not 0 < scan_timeout < float("inf"):
            raise ConfigError("sftp.scan_timeout_seconds должен быть положительным конечным числом.")

    return AppConfig(
        raw=raw,
        common_raw=common_raw,
        config_dir=config_path.parent,
        platform=platform_name,
        storage_mode=storage_mode,
        local_sync_root=local_sync_root,
        dry_run=bool(runtime.get("dry_run", False)),
        games=tuple(games),
        config_path=config_path,
        device_config_path=resolved_device_path,
    )


def resolve_from_config(config: AppConfig, value: str) -> Path:
    return managed_data_path(config.config_dir, value)
