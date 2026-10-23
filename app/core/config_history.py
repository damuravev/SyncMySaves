from __future__ import annotations

import re
import os
import shutil
import time
from datetime import datetime
from pathlib import Path

from .retention import DEFAULT_RETENTION_DAYS, is_link


def cleanup_config_history(path: Path, retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
    history = path.parent / "history"
    if not history.exists() or is_link(history) or not history.is_dir():
        return
    cutoff = time.time() - retention_days * 86400
    for version in history.iterdir():
        # copy2 preserves the old config's mtime. Use the archive date instead,
        # including for versions written before retention was introduced.
        match = re.fullmatch(r"(?:config|device)_(\d{8}_\d{6}_\d{6})\.yaml", version.name)
        if match is None:
            continue
        try:
            if is_link(version) or not version.is_file():
                continue
            archived_at = datetime.strptime(match[1], "%Y%m%d_%H%M%S_%f").timestamp()
        except (OSError, ValueError):
            continue
        if archived_at < cutoff:
            try:
                version.unlink(missing_ok=True)
            except OSError:
                pass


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
