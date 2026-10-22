"""Conservative offline config editor, run manually by the server owner only.

No SSH, SFTP, game directory traversal or automatic server migration lives here.
Only standard-library dependencies are required on the server.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from core.cli import ArgumentParser


class MigrationError(ValueError):
    pass


def convert(text: str) -> str:
    section = None
    found = set()
    result = []
    values = {("config_sync", "directory"): (".savesync", ".syncmysaves"),
              ("sync", "temp_suffix"): (".savesync.tmp", ".syncmysaves.tmp")}
    for line in text.splitlines(keepends=True):
        top = re.match(r"^([A-Za-z_][A-Za-z_0-9]*):([^\r\n]*)", line)
        if top:
            section = top[1]
            if section in {"config_sync", "sync"} and top[2].strip() and not top[2].lstrip().startswith("#"):
                raise MigrationError("Разделы config_sync и sync должны быть записаны отдельными строками, без фигурных скобок. Исправьте формат в редакторе и повторите.")
        for (target, key), (old, new) in values.items():
            if section != target:
                continue
            match = re.match(r"^( +" + key + r":\s*)(['\"]?)([^'\"\s#]+)\2([ \t]*(?:#[^\r\n]*)?)(\r?\n)?$", line)
            if match:
                if (target, key) in found or match[3] not in {old, new}:
                    raise MigrationError(f"Нестандартный или повторный параметр {target}.{key}. Измените его вручную по инструкции.")
                found.add((target, key))
                line = match[1] + match[2] + new + match[2] + match[4] + (match[5] or "")
        result.append(line)
    if ("config_sync", "directory") not in found:
        raise MigrationError("Не найден обычный параметр config_sync.directory. Исправьте его вручную по инструкции.")
    return "".join(result)


def migrate(path: Path):
    if path.is_symlink() or not path.is_file():
        raise MigrationError("Выберите обычный существующий файл общего конфига.")
    original = path.stat()
    text = path.read_bytes().decode("utf-8")
    converted = convert(text)
    if converted == text:
        print("Служебные параметры уже используют SyncMySaves. Файл не изменён.")
        return
    backup = path.with_name(path.name + ".savesync.bak")
    # Exclusive backup creation: retry cannot overwrite the rollback original.
    with backup.open("xb") as stream:
        stream.write(path.read_bytes())
    shutil.copystat(path, backup)
    descriptor, name = tempfile.mkstemp(prefix=".syncmysaves-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(converted)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copystat(path, temporary)
        os.utime(temporary, ns=(original.st_atime_ns, original.st_mtime_ns))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Изменены только служебные параметры. Прежний файл: {backup}")


def main():
    parser = ArgumentParser(description="Ручная подготовка общего конфига на сервере без доступа к сохранениям")
    parser.add_argument("--config", required=True, help="Полный путь к перенесённому серверному config.yaml")
    args = parser.parse_args()
    try:
        migrate(Path(args.config).expanduser())
        return 0
    except (OSError, MigrationError) as exc:
        print(f"Подготовка остановлена: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
