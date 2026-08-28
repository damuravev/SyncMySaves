from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError


@dataclass(frozen=True)
class GameConfig:
    game_id: str
    name: str
    windows_path: str
    steamos_path: str
    enabled: bool = True


@dataclass(frozen=True)
class AppConfig:
    raw: dict[str, Any]
    config_dir: Path
    platform: str
    dry_run: bool
    games: tuple[GameConfig, ...]

    def section(self, name: str) -> dict[str, Any]:
        value = self.raw.get(name, {})
        return value if isinstance(value, dict) else {}


def _require_mapping(data: Any, name: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError(f"Раздел '{name}' должен быть YAML-объектом.")
    return data


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"Конфиг не найден: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Ошибка YAML: {exc}") from exc

    raw = _require_mapping(raw, "root")
    runtime = _require_mapping(raw.get("runtime", {}), "runtime")
    platform_name = str(runtime.get("platform", "")).strip().lower()
    if platform_name not in {"windows", "steamos"}:
        raise ConfigError("runtime.platform должен быть 'windows' или 'steamos'.")

    games_raw = _require_mapping(raw.get("games", {}), "games")
    games: list[GameConfig] = []
    for game_id, item in games_raw.items():
        item = _require_mapping(item, f"games.{game_id}")
        if not bool(item.get("enabled", True)):
            continue
        windows_path = str(item.get("windows", "")).strip()
        steamos_path = str(item.get("steamos", "")).strip()
        if not windows_path or not steamos_path:
            raise ConfigError(f"У игры '{game_id}' должны быть заполнены windows и steamos.")
        games.append(GameConfig(
            game_id=str(game_id),
            name=str(item.get("name", game_id)),
            windows_path=windows_path,
            steamos_path=steamos_path,
            enabled=True,
        ))

    if not games:
        raise ConfigError("В конфиге нет включенных игр.")

    paths = _require_mapping(raw.get("paths", {}), "paths")
    if not str(paths.get("windows_sync_root", "")).strip():
        raise ConfigError("paths.windows_sync_root обязателен.")
    if platform_name == "steamos":
        if not str(paths.get("sftp_sync_root", "")).strip():
            raise ConfigError("paths.sftp_sync_root обязателен для SteamOS.")
        _require_mapping(raw.get("sftp", {}), "sftp")

    return AppConfig(
        raw=raw,
        config_dir=config_path.parent,
        platform=platform_name,
        dry_run=bool(runtime.get("dry_run", False)),
        games=tuple(games),
    )


def resolve_from_config(config: AppConfig, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (config.config_dir / path).resolve()
