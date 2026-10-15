from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import os
from pathlib import Path
import re
from typing import Any

import yaml

from .errors import ConfigError
from .file_filter import FileSelector
from .layout import managed_data_path
from .retention import backup_retention_days


PLATFORMS = {"windows": "Windows", "linux": "Linux", "steamos": "SteamOS"}


@dataclass(frozen=True)
class GameConfig:
    game_id: str
    name: str
    local_path: str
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
    device_raw: dict[str, Any]
    skipped_games: tuple[tuple[str, str], ...]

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


def expand_game_path(value: str) -> str:
    return os.path.expanduser(os.path.expandvars(value))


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
    device_raw: dict[str, Any] = {}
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
        device_raw = _require_mapping(device_raw, "device root")
        raw = _deep_merge(raw, device_raw)
    backup_retention_days(raw)
    runtime = _require_mapping(raw.get("runtime", {}), "runtime")
    platform_name = str(runtime.get("platform", "")).strip().lower()
    if platform_name not in PLATFORMS:
        raise ConfigError("runtime.platform должен быть windows, linux или steamos.")
    storage = _require_mapping(raw.get("storage", {}), "storage")
    legacy_mode = "local" if platform_name == "windows" else "sftp"
    storage_mode = str(storage.get("mode", legacy_mode)).strip().lower()
    if storage_mode not in {"local", "sftp"}:
        raise ConfigError("storage.mode должен быть 'local' или 'sftp'.")

    # Device game entries select paths; a downloaded catalogue cannot opt this
    # device into a game or replace its path, even on another PC with the same OS.
    games_raw = _require_mapping(common_raw.get("games", {}), "games")
    local_games = _require_mapping(device_raw.get("games", {}), "device.games")
    legacy_paths = "games" not in device_raw
    games: list[GameConfig] = []
    skipped: list[tuple[str, str]] = []
    for game_id, item in games_raw.items():
        if not isinstance(game_id, str) or not game_id or game_id in {".", ".."} or any(c in game_id for c in "/\\:\x00"):
            raise ConfigError(f"Некорректный ID игры: {game_id!r}.")
        item = _require_mapping(item, f"games.{game_id}")
        if not bool(item.get("enabled", True)):
            skipped.append((game_id, "отключена в общем каталоге"))
            continue
        local = _require_mapping(local_games.get(game_id, {}), f"device.games.{game_id}")
        if not bool(local.get("enabled", True)):
            skipped.append((game_id, "отключена на этом устройстве"))
            continue
        active_path = str(local.get("path", "")).strip()
        if not active_path and legacy_paths:
            active_path = str(item.get(platform_name, "")).strip()
        if not active_path:
            skipped.append((game_id, "не подключена на этом устройстве; используйте add_game"))
            continue
        filters = _require_mapping(item.get("filters", {}), f"games.{game_id}.filters")
        try:
            FileSelector.from_config(filters)
        except (ValueError, TypeError, re.error) as exc:
            raise ConfigError(f"Некорректные фильтры games.{game_id}: {exc}") from exc
        games.append(GameConfig(
            game_id=str(game_id),
            name=str(item.get("name", game_id)),
            enabled=True,
            filters=filters,
            local_path=expand_game_path(active_path),
        ))

    paths = _require_mapping(raw.get("paths", {}), "paths")
    local_paths = _require_mapping(device_raw.get("paths", {}), "device.paths")
    local_sync_root = str(local_paths.get("local_sync_root", local_paths.get("windows_sync_root",
                          paths.get("local_sync_root", paths.get("windows_sync_root", ""))))).strip()
    local_sync_root = expand_game_path(local_sync_root)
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
        device_raw=device_raw,
        skipped_games=tuple(skipped),
    )


def resolve_from_config(config: AppConfig, value: str) -> Path:
    return managed_data_path(config.config_dir, value)


def sanitize_common_config(path: Path) -> bool:
    """Remove legacy device settings without making an old catalogue newer."""
    from .yaml_edit import read_yaml, save_config

    common = read_yaml(path)
    changed = False
    for section in ("runtime", "storage", "paths", "sftp", "logging", "notifications", "setup"):
        if section in common:
            del common[section]
            changed = True
    backup = common.get("backup", {})
    if isinstance(backup, dict) and "directory" in backup:
        del backup["directory"]
        changed = True
    if changed:
        original = path.stat()
        save_config(path, common)
        # A formatting/migration write must not win over a newer server catalogue.
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    return changed


def pin_legacy_device_settings(config: AppConfig) -> AppConfig:
    """Capture old device settings before a shared catalogue can replace them."""
    if config.device_config_path is None:
        return config
    from .yaml_edit import read_yaml, save_config

    device = read_yaml(config.device_config_path)
    original = deepcopy(device)
    local_paths = device.get("paths", {})
    if isinstance(local_paths, dict) and "windows_sync_root" in local_paths:
        local_paths.setdefault("local_sync_root", local_paths["windows_sync_root"])

    def fill_missing(target: dict, source: dict) -> None:
        for key, value in source.items():
            if key not in target:
                target[key] = deepcopy(value)
            elif isinstance(target[key], dict) and isinstance(value, dict):
                fill_missing(target[key], value)

    for section in ("runtime", "storage", "paths", "sftp", "logging", "notifications"):
        source = config.common_raw.get(section, {})
        if isinstance(source, dict) and source:
            target = device.setdefault(section, {})
            if isinstance(target, dict):
                fill_missing(target, source)
    backup = config.common_raw.get("backup", {})
    if isinstance(backup, dict) and "directory" in backup:
        device.setdefault("backup", {}).setdefault("directory", backup["directory"])
    if "games" not in device:
        games = {}
        for game_id, item in config.common_raw.get("games", {}).items():
            path = str(item.get(config.platform, "") or "").strip()
            if path:
                games[game_id] = {"path": path, "enabled": bool(item.get("enabled", True))}
        device["games"] = games
    device_changed = device != original
    if device_changed:
        save_config(config.device_config_path, device, filter_hints=False)
    common_changed = sanitize_common_config(config.config_path)
    if device_changed or common_changed:
        return load_config(config.config_path, config.device_config_path)
    return config
