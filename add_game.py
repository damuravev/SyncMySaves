from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from core.game_id import make_game_id


def unique_id(base: str, games: dict) -> str:
    if base not in games:
        return base
    number = 2
    while f"{base}{number}" in games:
        number += 1
    return f"{base}{number}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Добавить игру в config.yaml")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--name")
    parser.add_argument("--windows")
    parser.add_argument("--steamos")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config_path = Path(args.config).expanduser().resolve()
    if not config_path.is_file():
        print(f"Конфиг не найден: {config_path}", file=sys.stderr)
        return 1
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(f"Не удалось прочитать конфиг: {exc}", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print("Корень конфига должен быть YAML-объектом.", file=sys.stderr)
        return 1

    name = (args.name or input("Название игры: ")).strip()
    windows = (args.windows if args.windows is not None else input("Путь к сохранениям в Windows (можно оставить пустым): ")).strip()
    steamos = (args.steamos if args.steamos is not None else input("Путь к сохранениям в SteamOS (можно оставить пустым): ")).strip()
    if not name:
        print("Название игры обязательно.", file=sys.stderr)
        return 1
    if not windows and not steamos:
        print("Нужно указать путь хотя бы для одной платформы.", file=sys.stderr)
        return 1

    games = data.setdefault("games", {})
    if not isinstance(games, dict):
        print("Раздел games должен быть YAML-объектом.", file=sys.stderr)
        return 1
    game_id = unique_id(make_game_id(name), games)
    games[game_id] = {"name": name, "enabled": True, "windows": windows, "steamos": steamos}

    temporary = config_path.with_suffix(config_path.suffix + ".tmp")
    temporary.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    temporary.replace(config_path)
    print(f"Игра добавлена: {name} (ID: {game_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
