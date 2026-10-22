from __future__ import annotations

import re
import os
import shutil
import time
from datetime import datetime
from pathlib import Path

from .retention import DEFAULT_RETENTION_DAYS


def cleanup_config_history(path: Path, retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
    # Migration rollback copies must survive normal retention policies.
    from .brand_migration import protect_migration_archives
    if protect_migration_archives(path.parent):
        return
    history = path.parent / "history"
    if not history.is_dir():
        return
    cutoff = time.time() - retention_days * 86400
    for version in history.iterdir():
        # copy2 preserves the old config's mtime. Use the archive date instead,
        # including for versions written before retention was introduced.
        match = re.fullmatch(r".+_(\d{8}_\d{6}_\d{6})\.[^.]+", version.name)
        if match is None or version.is_symlink() or not version.is_file():
            continue
        try:
            archived_at = datetime.strptime(match[1], "%Y%m%d_%H%M%S_%f").timestamp()
        except ValueError:
            continue
        if archived_at < cutoff:
            version.unlink(missing_ok=True)


def archive_legacy_config_backups(path: Path) -> None:
    """Archive standalone copies without removing rollback originals."""
    for suffix in (".savesync.bak", ".syncmysaves.bak", ".bak"):
        legacy = path.with_name(path.name + suffix)
        if legacy.is_file():
            from .credentials import protected_yaml_text
            protected = protected_yaml_text(legacy.read_text(encoding="utf-8"), path.parent)
            history = path.parent / "history"
            if not any(snapshot.read_text(encoding="utf-8") == protected
                       for snapshot in history.glob(f"{legacy.stem}_*{legacy.suffix}")
                       if snapshot.is_file() and not snapshot.is_symlink()):
                archive_config(legacy)


def archive_config(path: Path) -> Path:
    from .credentials import protected_yaml_text, write_private
    history = path.parent / "history"
    history.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = history / f"{path.stem}_{stamp}{path.suffix}"
    text = path.read_text(encoding="utf-8")
    protected = protected_yaml_text(text, path.parent)
    if protected == text:
        shutil.copy2(path, target)
    else:
        original = path.stat()
        write_private(target, protected)
        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
    return target
