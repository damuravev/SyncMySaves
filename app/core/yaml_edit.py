from __future__ import annotations

import io
from pathlib import Path

from ruamel.yaml import YAML
from .config_history import archive_config, archive_legacy_config_backups, cleanup_config_history
from .retention import backup_retention_days


FILTER_HINTS = """# SaveSync: памятка по фильтрам
# include пустой — разрешены все файлы; exclude пустой — нет исключений.
# Правила include объединяются по ИЛИ; затем применяются исключения exclude.
# files: точные пути относительно папки игры, например ['SaveGames/slot1.sav'].
# glob: маски, например ['*.sav', '**/*.sav']; для исключений — ['**/*.tmp'].
# regex: регулярные выражения, например ['(^|/)backup-[0-9]+\\.sav$'].
# Фильтры действуют и на бэкапы: включайте все сопутствующие файлы сохранения.
"""
OLD_HINTS = {
    "# include пустой — синхронизируются все файлы; exclude пустой — ничего не исключается.",
    "# Точные относительные пути, например: SaveGames/slot1.sav",
    "# Маски, например: '*.sav' или '**/*.tmp'",
    "# Регулярные выражения, например: '(^|/)backup-[0-9]+\\.sav$'",
}


def editor() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    return yaml


def read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    value = editor().load(path.read_text(encoding="utf-8"))
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Корень {path.name} должен быть YAML-объектом.")
    return value


def remove_old_hints(data) -> None:
    """Only edit YAML comment tokens, never matching text inside scalar values."""
    seen = set()

    def comments(value):
        if isinstance(value, (list, tuple)):
            for item in value:
                comments(item)
        elif hasattr(value, "value") and isinstance(value.value, str):
            value.value = "".join(line for line in value.value.splitlines(keepends=True)
                                  if line.strip() not in OLD_HINTS) or "\n"

    def walk(node):
        if id(node) in seen:
            return
        seen.add(id(node))
        if hasattr(node, "ca"):
            comments(node.ca.comment)
            comments(node.ca.end)
            for item in node.ca.items.values():
                comments(item)
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)


def save_config(path: Path, data: dict, filter_hints: bool = True, *, retention_days: int | None = None) -> None:
    configured_retention = backup_retention_days(data)
    if retention_days is None:
        retention_days = configured_retention
    buffer = io.StringIO()
    yaml = editor()
    if filter_hints:
        remove_old_hints(data)
    yaml.dump(data, buffer)
    text = buffer.getvalue()
    if filter_hints:
        if "# SaveSync: памятка по фильтрам" not in text.splitlines():
            text = FILTER_HINTS + "\n" + text
    # Validate before backing up or replacing an existing configuration.
    yaml.load(text)
    archive_legacy_config_backups(path)
    cleanup_config_history(path, retention_days)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        if path.exists():
            archive_config(path)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
