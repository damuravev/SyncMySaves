from __future__ import annotations

from dataclasses import dataclass, field, replace
from copy import deepcopy
import os
from pathlib import Path
import re
from typing import Any

import yaml

from .errors import ConfigError
from .console import wait_on_exit
from .credentials import restore_secrets
from .file_filter import FileSelector
from .layout import managed_data_path
from .retention import backup_retention_days


PLATFORMS = {"windows": "Windows", "linux": "Linux", "steamos": "SteamOS"}
LOCAL_SFTP_KEYS = ("auth", "scan_channels", "scan_timeout_seconds")
# Whole sections and individual fields that describe this machine. All other
# supported policy fields stay in the common configuration.
LOCAL_SECTIONS = ("runtime", "storage", "paths", "notifications", "setup")
LOCAL_FIELDS = {
    "sftp": LOCAL_SFTP_KEYS,
    "logging": ("directory",),
    "backup": ("directory",),
}
SHARED_POLICY_FIELDS = {
    "logging": ("level", "retention_days", "max_bytes", "backup_count"),
    "backup": ("retention_days",),
}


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
    migrated_policies: dict[str, dict] = field(default_factory=dict)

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


def load_config(path: str | Path, device_path: str | Path | None = None, *,
                common_text: str | None = None) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"Конфиг не найден: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8") if common_text is None else common_text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Ошибка YAML: {exc}") from exc

    raw = _require_mapping(raw, "root")
    common_raw = raw
    raw = restore_secrets(raw, config_path.parent)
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
        raw = _deep_merge(raw, restore_secrets(device_raw, resolved_device_path.parent))
    backup_retention_days(raw)
    wait_on_exit(raw)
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
            skipped.append((game_id, "не подключена на этом устройстве; используйте manage_games"))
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


def _sanitize_common_data(common: dict) -> bool:
    changed = False
    for section in LOCAL_SECTIONS:
        if section in common:
            del common[section]
            changed = True
    for section, keys in LOCAL_FIELDS.items():
        settings = common.get(section, {})
        if isinstance(settings, dict):
            for key in keys:
                if key in settings:
                    del settings[key]
                    changed = True
    return changed


def save_common_settings(path: Path, common: dict, *, retention_days: int | None = None) -> None:
    """Preserve catalogue age when only migrating/bootstraping connection settings."""
    from .yaml_edit import save_config

    original = path.stat()
    save_config(path, common, retention_days=retention_days)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))


def sanitize_common_config(path: Path, device_path: Path | None = None) -> bool:
    """Remove local settings, retaining shared SSH values and their comments."""
    from .yaml_edit import read_yaml

    common = read_yaml(path)
    changed = _sanitize_common_data(common)
    if changed:
        device = read_yaml(device_path) if device_path is not None else None
        save_common_settings(path, common, retention_days=backup_retention_days(common, device))
    return changed


def _copy_yaml_key(target: dict, source: dict, key: str) -> None:
    target[key] = deepcopy(source[key])
    if hasattr(source, "ca") and hasattr(target, "ca") and key in source.ca.items:
        target.ca.items[key] = deepcopy(source.ca.items[key])


def _shared_sftp_from_history(path: Path, settings: dict) -> dict:
    """Recover comments archived when an earlier release moved SSH values locally."""
    from .yaml_edit import read_yaml
    from ruamel.yaml.error import YAMLError

    for archived in sorted((path.parent / "history").glob(f"{path.stem}_*{path.suffix}"), reverse=True):
        if archived.is_symlink() or not archived.is_file():
            continue
        try:
            candidate = read_yaml(archived).get("sftp", {})
        except (OSError, ValueError, YAMLError):
            continue
        if isinstance(candidate, dict) and candidate.get("host") == settings.get("host"):
            shared = {key: value for key, value in candidate.items() if key not in LOCAL_SFTP_KEYS}
            if shared and all(settings.get(key) == value for key, value in shared.items()):
                return candidate
    return settings


def retain_migrated_policies(config: AppConfig) -> bool:
    """Finish policy migration only after a successful common-config exchange."""
    if not config.migrated_policies:
        return False
    from .yaml_edit import read_yaml, save_config
    from ruamel.yaml.comments import CommentedMap

    common = read_yaml(config.config_path)
    device = read_yaml(config.device_config_path)
    common_changed = device_changed = False
    for section, settings in config.migrated_policies.items():
        shared = common.setdefault(section, CommentedMap())
        for key in settings:
            if key not in shared:
                _copy_yaml_key(shared, settings, key)
                common_changed = True
            if shared[key] != settings[key]:
                # A pre-existing device choice differs from the newer server
                # policy. Preserve it as a local override, rather than changing
                # retention and deleting this device's data during migration.
                local = device.setdefault(section, CommentedMap())
                if key not in local:
                    _copy_yaml_key(local, settings, key)
                    device_changed = True
            else:
                local = device.get(section, {})
                if key in local and local[key] == shared[key]:
                    del local[key]
                    if not local:
                        del device[section]
                    device_changed = True
    retention_days = backup_retention_days(common, device)
    if common_changed:
        save_common_settings(config.config_path, common, retention_days=retention_days)
    if device_changed:
        save_config(config.device_config_path, device, filter_hints=False, retention_days=retention_days)
    return common_changed or device_changed


def pin_legacy_device_settings(config: AppConfig) -> AppConfig:
    """Capture old device settings before a shared catalogue can replace them."""
    if config.device_config_path is None:
        return config
    from .yaml_edit import read_yaml, save_config
    from ruamel.yaml.comments import CommentedMap

    common = read_yaml(config.config_path)
    device = read_yaml(config.device_config_path)
    original = deepcopy(device)
    local_paths = device.get("paths", {})
    if isinstance(local_paths, dict) and "windows_sync_root" in local_paths:
        local_paths.setdefault("local_sync_root", local_paths["windows_sync_root"])

    def fill_missing(target: dict, source: dict) -> None:
        for key, value in source.items():
            if key not in target:
                _copy_yaml_key(target, source, key)
            elif isinstance(target[key], dict) and isinstance(value, dict):
                fill_missing(target[key], value)

    for section in LOCAL_SECTIONS:
        source = common.get(section, {})
        if isinstance(source, dict) and source:
            target = device.setdefault(section, CommentedMap())
            if isinstance(target, dict):
                fill_missing(target, source)
    for section, keys in LOCAL_FIELDS.items():
        source = common.get(section, {})
        if isinstance(source, dict):
            for key in keys:
                if key in source:
                    target = device.setdefault(section, CommentedMap())
                    if key not in target:
                        _copy_yaml_key(target, source, key)

    # Restore shared SSH settings moved to device.yaml by 1.4.0–1.4.2.
    # Different existing values remain explicit device overrides; never replace
    # an established common endpoint with another device's address.
    common_changed = False
    local_sftp = device.get("sftp", {})
    if isinstance(local_sftp, dict) and any(key not in LOCAL_SFTP_KEYS for key in local_sftp):
        source = _shared_sftp_from_history(config.config_path, local_sftp)
        for key in list(local_sftp):
            if key in LOCAL_SFTP_KEYS:
                continue
            shared_sftp = common.setdefault("sftp", CommentedMap())
            if key not in shared_sftp:
                if not shared_sftp and hasattr(source, "ca") and hasattr(shared_sftp, "ca"):
                    shared_sftp.ca.comment = deepcopy(source.ca.comment)
                _copy_yaml_key(shared_sftp, source if key in source else local_sftp, key)
                common_changed = True
            if local_sftp[key] == shared_sftp[key]:
                del local_sftp[key]
        if not local_sftp:
            device.pop("sftp", None)
    # Promote policy fields stored locally by earlier releases. Existing
    # differing values remain overrides, preserving this device's behavior.
    migrated_policies = {}
    exchange_enabled = bool(config.section("config_sync").get("enabled", False))
    for section, keys in SHARED_POLICY_FIELDS.items():
        source = device.get(section, {})
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key not in source:
                continue
            target = common.setdefault(section, CommentedMap())
            if key not in target:
                if not target and hasattr(source, "ca") and hasattr(target, "ca"):
                    target.ca.comment = deepcopy(source.ca.comment)
                _copy_yaml_key(target, source, key)
                common_changed = True
            if source[key] == target[key]:
                if exchange_enabled:
                    # Keep the local copy until exchange succeeds. A failed
                    # connection must leave enough information for a retry.
                    migrated = migrated_policies.setdefault(section, CommentedMap())
                    _copy_yaml_key(migrated, source, key)
                else:
                    del source[key]
        if not source and section in device:
            del device[section]
    if "games" not in device:
        games = {}
        for game_id, item in config.common_raw.get("games", {}).items():
            path = str(item.get(config.platform, "") or "").strip()
            if path:
                games[game_id] = {"path": path, "enabled": bool(item.get("enabled", True))}
        device["games"] = games
    common_changed = _sanitize_common_data(common) or common_changed
    retention_days = backup_retention_days(common, device)
    if common_changed:
        # Save shared values before removing their redundant local copies.
        save_common_settings(config.config_path, common, retention_days=retention_days)
    device_changed = device != original
    if device_changed:
        save_config(config.device_config_path, device, filter_hints=False, retention_days=retention_days)
    if device_changed or common_changed or migrated_policies:
        return replace(load_config(config.config_path, config.device_config_path), migrated_policies=migrated_policies)
    return config
