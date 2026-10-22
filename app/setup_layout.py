from __future__ import annotations

from copy import deepcopy
import os
import shutil

from core.cli import ArgumentParser

from core.layout import ROOT, prepare_layout
from core.config import LOCAL_FIELDS, LOCAL_SECTIONS
from core.retention import backup_retention_days
from core.yaml_edit import read_yaml, save_config


PLATFORMS = ("windows", "linux", "steamos")
WINDOWS_LAUNCHERS = ("run.bat", "manage_games.bat", "run_ui.vbs")
POSIX_LAUNCHERS = ("run.sh", "manage_games.sh", "run_ui.sh")
LEGACY_LAUNCHERS = ("add_game.bat", "add_game.sh")


def create_device_config(config, template, device, platform: str) -> None:
    """Keep a pre-device installation's local settings when creating its profile."""
    common = read_yaml(config)
    settings = read_yaml(template)

    def merge(target: dict, overrides: dict) -> None:
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                merge(target[key], value)
            else:
                target[key] = deepcopy(value)

    for section in LOCAL_SECTIONS:
        if section in common:
            if not isinstance(common[section], dict):
                raise ValueError(f"Раздел '{section}' должен быть YAML-объектом.")
            if section not in settings:
                settings[section] = deepcopy(common[section])
            else:
                merge(settings[section], common[section])
    for section, keys in LOCAL_FIELDS.items():
        source = common.get(section, {})
        if not isinstance(source, dict):
            raise ValueError(f"Раздел '{section}' должен быть YAML-объектом.")
        local = {key: source[key] for key in keys if key in source}
        if local:
            merge(settings.setdefault(section, {}), local)
    settings["runtime"]["platform"] = platform
    old_paths = common.get("paths", {})
    if "windows_sync_root" in old_paths and "local_sync_root" not in old_paths:
        settings["paths"]["local_sync_root"] = deepcopy(old_paths["windows_sync_root"])
    # Only old direct per-OS paths were implicit bindings. Shared path_templates
    # are suggestions and must not opt a new device into every game.
    for game_id, item in common.get("games", {}).items():
        if isinstance(item, dict):
            path = str(item.get(platform, "") or "").strip()
            if path:
                settings["games"][game_id] = {
                    "path": path,
                    "enabled": bool(item.get("enabled", True)),
                }
    if common.get("paths") or common.get("sftp", {}).get("auth"):
        settings["setup"]["configured"] = True
    save_config(device, settings, filter_hints=False, retention_days=backup_retention_days(common, settings))


def install_launchers(root, platform: str) -> None:
    """Expose only this device's launchers, keeping their sources inside app/."""
    if platform == "windows":
        sources = WINDOWS_LAUNCHERS
        targets = WINDOWS_LAUNCHERS
        directory = "windows"
    else:
        sources = POSIX_LAUNCHERS
        targets = POSIX_LAUNCHERS
        directory = "posix"
    source_dir = root / "app" / "launchers" / directory
    # Validate before changing the user's root folder. A damaged download must
    # not remove the previous working launchers or installer.
    prepared = []
    for source, target in zip(sources, targets):
        if not (source_dir / source).is_file():
            raise FileNotFoundError(f"Отсутствует файл запуска: {source_dir / source}")
        data = None
        if platform == "windows":
            # Batch files must not depend on the checkout's line endings or
            # cmd.exe interpreting UTF-8 text while its code page changes.
            text = (source_dir / source).read_text(encoding="ascii")
            data = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n").encode("ascii")
        prepared.append((source, target, data))
    for source, target, data in prepared:
        destination = root / target
        if data is not None:
            destination.write_bytes(data)
        else:
            shutil.copy2(source_dir / source, destination)
        if platform != "windows":
            destination.chmod(destination.stat().st_mode | 0o111)
    for name in (*WINDOWS_LAUNCHERS, *POSIX_LAUNCHERS, *LEGACY_LAUNCHERS):
        if name not in targets:
            (root / name).unlink(missing_ok=True)
    foreign_installer = "install.sh" if platform == "windows" else "install.bat"
    (root / foreign_installer).unlink(missing_ok=True)
    own_installer = root / ("install.bat" if platform == "windows" else "install.sh")
    if platform != "windows" and own_installer.exists():
        own_installer.chmod(own_installer.stat().st_mode | 0o111)


def main() -> None:
    parser = ArgumentParser(description="Подготовка файлов SyncMySaves")
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    args = parser.parse_args()
    config = prepare_layout()
    templates = ROOT / "app" / "templates"
    existing_common = config.exists()
    if not existing_common:
        shutil.copy2(templates / "config.example.yaml", config)
        # A new device must download the existing shared catalogue before its
        # first local edit, regardless of the date of the downloaded release.
        os.utime(config, (0, 0))
    device = config.with_name("device.yaml")
    if not device.exists():
        template = templates / f"device.{args.platform}.example.yaml"
        if existing_common:
            create_device_config(config, template, device, args.platform)
        else:
            shutil.copy2(template, device)
    install_launchers(ROOT, args.platform)
    print("Настройки: config/; журналы, состояние и резервные копии: data/.")
    print("Установка готова. Откройте manage_games двойным щелчком: программа поможет настроить подключение и выбрать игры.")


if __name__ == "__main__":
    main()
