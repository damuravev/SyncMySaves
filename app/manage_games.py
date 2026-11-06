from __future__ import annotations

import argparse
import logging
from contextlib import contextmanager
import sys
from copy import deepcopy
from pathlib import Path

try:
    from ruamel.yaml.error import YAMLError
except ModuleNotFoundError:
    raise SystemExit("Не установлены зависимости SyncMySaves. Запустите install.bat или install.sh в основной папке.")

from core.yaml_edit import read_yaml, save_config
from core.layout import prepare_layout

from core.game_id import make_game_id
from core.config import load_config, pin_legacy_device_settings, resolve_from_config
from core.retention import backup_retention_days
from core.cli import ArgumentParser
from core.config_sync import exchange_catalogue
from core.connection_setup import confirm_server
from core.errors import SyncMySavesError
from core.lock import SingleInstanceLock
from core.sftp_client import connect_sftp
from core.transport_factory import create_shared_transport

PLATFORMS = ("windows", "linux", "steamos")
PLATFORM_NAMES = {"windows": "Windows", "linux": "Linux", "steamos": "SteamOS"}


def unique_id(base: str, games: dict) -> str:
    if base not in games:
        return base
    number = 2
    while f"{base}{number}" in games:
        number += 1
    return f"{base}{number}"


def parse_args() -> argparse.Namespace:
    parser = ArgumentParser(description="Управление играми: подключение, изменение пути и отключение на этом устройстве")
    parser.add_argument("--config", default=None)
    parser.add_argument("--device-config", default=None)
    parser.add_argument("--game-id", help="Подключить или изменить существующую игру по ID")
    parser.add_argument("--name")
    parser.add_argument("--path", help="Путь к сохранениям на этом устройстве")
    parser.add_argument("--disable", action="store_true", help="Отключить игру только на этом устройстве")
    parser.add_argument("--private-path", action="store_true", help="Не добавлять локальный путь в общие подсказки")
    for platform in PLATFORMS:
        parser.add_argument(f"--{platform}", help=f"Добавить общую подсказку пути для {PLATFORM_NAMES[platform]}")
    return parser.parse_args()


def device_config_path(config_path: Path, device_argument: str | None) -> Path:
    if device_argument is None:
        return config_path.with_name("device.yaml")
    path = Path(device_argument).expanduser()
    return path if path.is_absolute() else config_path.parent / path


def detect_platform(data: dict, config_path: Path, device_argument: str | None) -> str | None:
    runtime = data.get("runtime", {}) or {}
    platform = str(runtime.get("platform", "")).strip().lower() if isinstance(runtime, dict) else ""
    device_path = device_config_path(config_path, device_argument)
    device = read_yaml(device_path)
    device_runtime = device.get("runtime", {}) or {}
    if isinstance(device_runtime, dict) and device_runtime.get("platform"):
        platform = str(device_runtime["platform"]).strip().lower()
    return platform if platform in PLATFORMS else None


def path_suggestions(item: dict, platform: str) -> list[str]:
    templates = item.get("path_templates", {})
    values = templates.get(platform, []) if isinstance(templates, dict) else []
    if not isinstance(values, list):
        values = []
    result = [value.strip() for value in values if isinstance(value, str) and value.strip()]
    legacy = item.get(platform)
    if isinstance(legacy, str) and legacy.strip():
        result.append(legacy.strip())
    return list(dict.fromkeys(result))


def choose_existing(candidates: list[tuple[str, dict]], platform: str, local_games: dict) -> str | None:
    if not candidates:
        return None
    print(f"\nИгры из общего каталога. Это устройство: {PLATFORM_NAMES[platform]}.")
    for index, (game_id, item) in enumerate(candidates, 1):
        local = local_games.get(game_id, {})
        connected = isinstance(local, dict) and local.get("enabled", True) and str(local.get("path", "")).strip()
        status = "подключена; можно изменить путь" if connected else "не подключена"
        print(f"  {index}. {item.get('name', game_id)} ({game_id}) — {status}")
    print("  0. Добавить новую игру")
    choice = input("Выберите игру для этого устройства [1]: ").strip() or "1"
    if choice == "0":
        return None
    try:
        index = int(choice) - 1
        return candidates[index][0] if 0 <= index < len(candidates) else ""
    except ValueError:
        return ""


def migrate_local_games(device: dict, games: dict, platform: str) -> dict:
    """Preserve the old implicit subscriptions when first adding explicit local ones."""
    if "games" not in device:
        device["games"] = {
            str(game_id): {"path": item[platform].strip(), "enabled": bool(item.get("enabled", True))}
            for game_id, item in games.items()
            if isinstance(item, dict) and isinstance(item.get(platform), str) and item[platform].strip()
        }
    local_games = device["games"]
    if not isinstance(local_games, dict):
        raise ValueError("Раздел games в device.yaml должен быть YAML-объектом.")
    return local_games


def choose_path(item: dict, platform: str, local: dict) -> str:
    suggestions = path_suggestions(item, platform)
    current = str(local.get("path", "")).strip()
    default = current or (suggestions[0] if suggestions else "")
    if suggestions:
        print(f"Готовые пути для {PLATFORM_NAMES[platform]} из общего каталога:")
        for index, value in enumerate(suggestions, 1):
            print(f"  {index}. {value}")
        print("Введите номер готового пути или свой путь.")
    prompt = f"Путь к сохранениям на этом устройстве [{default}]: " if default else "Путь к сохранениям на этом устройстве: "
    value = input(prompt).strip()
    if value.isdecimal() and 1 <= int(value) <= len(suggestions):
        return suggestions[int(value) - 1]
    return value or default


def add_path_hint(item: dict, platform: str, path: str) -> None:
    if not path or path in path_suggestions(item, platform):
        return
    templates = item.setdefault("path_templates", {})
    if not isinstance(templates, dict):
        raise ValueError("Раздел path_templates должен быть YAML-объектом.")
    values = templates.setdefault(platform, [])
    if not isinstance(values, list):
        raise ValueError(f"path_templates.{platform} должен быть списком путей.")
    values.append(path)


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


@contextmanager
def catalogue_session(config_path: Path, device_argument: str | None):
    """Refresh before the menu and publish edits while holding the sync lock."""
    common = read_yaml(config_path)
    sync_settings = common.get("config_sync", {}) or {}
    if not isinstance(sync_settings, dict):
        raise ValueError("Раздел config_sync должен быть YAML-объектом.")
    if not bool(sync_settings.get("enabled", False)):
        yield lambda: None
        return
    config = load_config(config_path, device_argument)
    lock = resolve_from_config(config, str(config.section("runtime").get("lock_file", ".syncmysaves.lock")))
    logger = logging.getLogger("syncmysaves.catalogue")
    ssh = sftp = None
    with SingleInstanceLock(lock):
        try:
            config = pin_legacy_device_settings(config)
            if config.storage_mode == "sftp":
                ssh, sftp = connect_sftp(config.section("sftp"), logger, confirm_host_key=confirm_server)
            print("Получение общего каталога игр…")
            config, _ = exchange_catalogue(config, sftp, logger)
            known_games = set(config.common_raw.get("games", {}))

            def publish():
                updated = load_config(config_path, device_argument)
                # Register new games without asking the user to create server folders.
                for game_id in set(updated.common_raw.get("games", {})) - known_games:
                    shared = create_shared_transport(updated, sftp, game_id)
                    try:
                        shared.make_parent_dirs(".syncmysaves-directory")
                    finally:
                        if updated.storage_mode == "local":
                            shared.close()
                exchange_catalogue(updated, sftp, logger)
                print("Каталог игр сохранён в общем хранилище.")

            yield publish
        finally:
            try:
                if sftp is not None:
                    sftp.close()
            finally:
                if ssh is not None:
                    ssh.close()


def main() -> int:
    args = parse_args()
    try:
        config_path = Path(args.config).expanduser().resolve() if args.config else prepare_layout()
        from core.connection_setup import ensure_connection_setup
        ensure_connection_setup(config_path, args.device_config)
        with catalogue_session(config_path, args.device_config) as publish:
            result = edit_game(args, config_path)
            if result == 0:
                publish()
            return result
    except (OSError, ValueError, YAMLError, SyncMySavesError, EOFError) as exc:
        print(f"Не удалось настроить игру: {exc}\nПроверьте подключение и повторите запуск. Уже сохранённые настройки остаются на устройстве.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Настройка отменена.")
        return 1


def edit_game(args, config_path: Path) -> int:
    if not config_path.is_file():
        print(f"Конфиг не найден: {config_path}", file=sys.stderr)
        return 1
    try:
        data = read_yaml(config_path)
    except (OSError, ValueError, YAMLError) as exc:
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
        device_path = device_config_path(config_path, args.device_config)
        device = read_yaml(device_path)
        original_device = deepcopy(device)
        if platform is None:
            raise ValueError("Укажите runtime.platform в локальном device.yaml: windows, linux или steamos.")
        runtime = device.setdefault("runtime", {})
        if not isinstance(runtime, dict):
            raise ValueError("Раздел runtime в device.yaml должен быть YAML-объектом.")
        runtime["platform"] = platform
        local_games = migrate_local_games(device, games, platform)
    except (OSError, ValueError, YAMLError) as exc:
        print(f"Не удалось прочитать device.yaml: {exc}", file=sys.stderr)
        return 1

    original_data = deepcopy(data)
    selected_id = args.game_id
    if selected_id is None and args.name is None:
        selected_id = choose_existing([(str(key), item) for key, item in games.items() if isinstance(item, dict)],
                                      platform, local_games)
        if selected_id == "":
            print("Некорректный номер игры.", file=sys.stderr)
            return 1

    if selected_id is not None:
        item = games.get(selected_id)
        if not isinstance(item, dict):
            print(f"Игра с ID '{selected_id}' не найдена.", file=sys.stderr)
            return 1
        created = False
    else:
        if args.disable:
            print("Для отключения выберите существующую игру или укажите --game-id.", file=sys.stderr)
            return 1
        name = (args.name if args.name is not None else input("Название игры: ")).strip()
        if not name:
            print("Название игры обязательно.", file=sys.stderr)
            return 1
        selected_id = unique_id(make_game_id(name), games)
        item = {"name": name, "enabled": True, "path_templates": {}}
        games[selected_id] = item
        created = True

    local = local_games.setdefault(selected_id, {})
    if not isinstance(local, dict):
        print(f"Раздел games.{selected_id} в device.yaml должен быть YAML-объектом.", file=sys.stderr)
        return 1
    if args.disable:
        local["enabled"] = False
    else:
        supplied = args.path if args.path is not None else getattr(args, platform)
        value = supplied.strip() if supplied is not None else choose_path(item, platform, local)
        if not value:
            print("Путь не заполнен; конфиги не изменены.", file=sys.stderr)
            return 1
        local["path"] = value
        local["enabled"] = True

    try:
        if not args.disable:
            ensure_filter_template(item)
            for hint_platform in PLATFORMS:
                hint = getattr(args, hint_platform)
                private_local_hint = args.private_path and hint_platform == platform and hint is not None and hint.strip() == local["path"]
                if hint is not None and not private_local_hint:
                    add_path_hint(item, hint_platform, hint.strip())
            if not args.private_path:
                add_path_hint(item, platform, local["path"])
        if data != original_data:
            save_config(config_path, data, retention_days=backup_retention_days(data, device))
        if device != original_device:
            device_path.parent.mkdir(parents=True, exist_ok=True)
            save_config(device_path, device, filter_hints=False, retention_days=backup_retention_days(data, device))
    except (OSError, ValueError, YAMLError) as exc:
        print(f"Не удалось сохранить настройки: {exc}", file=sys.stderr)
        return 1

    if args.disable:
        print(f"Игра отключена на этом устройстве: {item.get('name', selected_id)} (ID: {selected_id})")
    else:
        action = "добавлена" if created else "обновлена"
        print(f"Игра {action}: {item.get('name', selected_id)} (ID: {selected_id})")
        print(f"Путь на этом устройстве: {local['path']}")
        if not args.private_path:
            print("Путь доступен как подсказка другим устройствам с той же ОС.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
