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
    parser.add_argument("--device-config", default=None)
    parser.add_argument("--game-id", help="Дополнить существующую игру по ID")
    parser.add_argument("--name")
    parser.add_argument("--windows")
    parser.add_argument("--steamos")
    return parser.parse_args()


def read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    value = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return value if isinstance(value, dict) else {}


def detect_platform(data: dict, config_path: Path, device_argument: str | None) -> str | None:
    runtime = data.get("runtime", {}) or {}
    platform = str(runtime.get("platform", "")).strip().lower() if isinstance(runtime, dict) else ""
    device_path = Path(device_argument).expanduser() if device_argument else config_path.with_name("device.yaml")
    if not device_path.is_absolute():
        device_path = config_path.parent / device_path
    device = read_yaml(device_path)
    device_runtime = device.get("runtime", {}) or {}
    if isinstance(device_runtime, dict) and device_runtime.get("platform"):
        platform = str(device_runtime["platform"]).strip().lower()
    return platform if platform in {"windows", "steamos"} else None


def incomplete_games(games: dict, platform: str | None) -> list[tuple[str, dict]]:
    result: list[tuple[str, dict]] = []
    for game_id, item in games.items():
        if not isinstance(item, dict):
            continue
        if platform:
            other = "steamos" if platform == "windows" else "windows"
            if not str(item.get(platform, "")).strip() and str(item.get(other, "")).strip():
                result.append((str(game_id), item))
        elif bool(str(item.get("windows", "")).strip()) != bool(str(item.get("steamos", "")).strip()):
            result.append((str(game_id), item))
    return result


def choose_existing(candidates: list[tuple[str, dict]], platform: str | None) -> str | None:
    if not candidates:
        return None
    label = "Windows" if platform == "windows" else "SteamOS" if platform == "steamos" else "второй платформы"
    print(f"\nНайдены игры без пути для {label}:")
    for index, (game_id, item) in enumerate(candidates, 1):
        print(f"  {index}. {item.get('name', game_id)} ({game_id})")
    print("  0. Добавить новую игру")
    choice = input("Выберите игру для дополнения [1]: ").strip() or "1"
    if choice == "0":
        return None
    try:
        index = int(choice) - 1
        return candidates[index][0] if 0 <= index < len(candidates) else ""
    except ValueError:
        return ""


def save_config(config_path: Path, data: dict) -> None:
    temporary = config_path.with_suffix(config_path.suffix + ".tmp")
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    temporary.write_text(add_filter_hints(dumped), encoding="utf-8")
    temporary.replace(config_path)


def add_filter_hints(yaml_text: str) -> str:
    """Добавляет комментарии к filter-шаблонам после safe_dump."""
    output: list[str] = []
    filters_indent: int | None = None
    group: str | None = None
    for line in yaml_text.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if filters_indent is not None and stripped and indent <= filters_indent:
            filters_indent = None
            group = None
        if stripped == "filters:":
            filters_indent = indent
            output.append(line)
            output.append(" " * (indent + 2) + "# include пустой — синхронизируются все файлы; exclude пустой — ничего не исключается.")
            continue
        if filters_indent is not None and stripped in {"include:", "exclude:"}:
            group = stripped[:-1]
            output.append(line)
            continue
        if filters_indent is not None and group and stripped.startswith("files:"):
            output.append(" " * indent + "# Точные относительные пути, например: SaveGames/slot1.sav")
        elif filters_indent is not None and group and stripped.startswith("glob:"):
            output.append(" " * indent + "# Маски, например: '*.sav' или '**/*.tmp'")
        elif filters_indent is not None and group and stripped.startswith("regex:"):
            output.append(" " * indent + "# Регулярные выражения, например: '(^|/)backup-[0-9]+\\.sav$'")
        output.append(line)
    return "\n".join(output) + ("\n" if yaml_text.endswith("\n") else "")


def ensure_filter_template(item: dict) -> None:
    filters = item.get("filters")
    if not isinstance(filters, dict):
        filters = {}
        item["filters"] = filters
    for group_name in ("include", "exclude"):
        group = filters.get(group_name)
        if not isinstance(group, dict):
            group = {}
            filters[group_name] = group
        for rule_name in ("files", "glob", "regex"):
            group.setdefault(rule_name, [])


def main() -> int:
    args = parse_args()
    config_path = Path(args.config).expanduser().resolve()
    if not config_path.is_file():
        print(f"Конфиг не найден: {config_path}", file=sys.stderr)
        return 1
    try:
        data = read_yaml(config_path)
    except (OSError, yaml.YAMLError) as exc:
        print(f"Не удалось прочитать конфиг: {exc}", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print("Корень конфига должен быть YAML-объектом.", file=sys.stderr)
        return 1

    games = data.setdefault("games", {})
    if not isinstance(games, dict):
        print("Раздел games должен быть YAML-объектом.", file=sys.stderr)
        return 1
    try:
        platform = detect_platform(data, config_path, args.device_config)
    except (OSError, yaml.YAMLError) as exc:
        print(f"Не удалось прочитать device.yaml: {exc}", file=sys.stderr)
        return 1

    selected_id = args.game_id
    if selected_id is None and args.name is None:
        selected_id = choose_existing(incomplete_games(games, platform), platform)
        if selected_id == "":
            print("Некорректный номер игры.", file=sys.stderr)
            return 1

    if selected_id is not None:
        item = games.get(selected_id)
        if not isinstance(item, dict):
            print(f"Игра с ID '{selected_id}' не найдена.", file=sys.stderr)
            return 1
        fields = (platform,) if platform else tuple(key for key in ("windows", "steamos") if not str(item.get(key, "")).strip())
        for field in fields:
            if field is None or str(item.get(field, "")).strip():
                continue
            supplied = args.windows if field == "windows" else args.steamos
            label = "Windows" if field == "windows" else "SteamOS"
            value = (supplied if supplied is not None else input(f"Путь к сохранениям в {label}: ")).strip()
            if not value:
                print(f"Путь для {label} не заполнен; конфиг не изменён.", file=sys.stderr)
                return 1
            item[field] = value
        ensure_filter_template(item)
        save_config(config_path, data)
        print(f"Игра обновлена: {item.get('name', selected_id)} (ID: {selected_id})")
        return 0

    name = (args.name or input("Название игры: ")).strip()
    windows = (args.windows if args.windows is not None else input("Путь к сохранениям в Windows (можно оставить пустым): ")).strip()
    steamos = (args.steamos if args.steamos is not None else input("Путь к сохранениям в SteamOS (можно оставить пустым): ")).strip()
    if not name:
        print("Название игры обязательно.", file=sys.stderr)
        return 1
    if not windows and not steamos:
        print("Нужно указать путь хотя бы для одной платформы.", file=sys.stderr)
        return 1

    game_id = unique_id(make_game_id(name), games)
    games[game_id] = {"name": name, "enabled": True, "windows": windows, "steamos": steamos}
    ensure_filter_template(games[game_id])

    save_config(config_path, data)
    print(f"Игра добавлена: {name} (ID: {game_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
