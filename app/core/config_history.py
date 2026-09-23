from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path


def archive_config(path: Path) -> Path:
    history = path.parent / "history"
    history.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = history / f"{path.stem}_{stamp}{path.suffix}"
    shutil.copy2(path, target)
    return target
