from __future__ import annotations

import argparse
import shutil

from core.layout import ROOT, prepare_layout


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", choices=("windows", "steamos"), required=True)
    args = parser.parse_args()
    config = prepare_layout()
    templates = ROOT / "app" / "templates"
    if not config.exists():
        shutil.copy2(templates / "config.example.yaml", config)
    device = config.with_name("device.yaml")
    if not device.exists():
        shutil.copy2(templates / f"device.{args.platform}.example.yaml", device)
    print("Настройки: config/; журналы, состояние и резервные копии: data/.")
    print("Установка готова. Для первого подключения настройте config/device.yaml и config/config.yaml.")


if __name__ == "__main__":
    main()
