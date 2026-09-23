from __future__ import annotations

from pathlib import Path
from .config_history import archive_config


ROOT = Path(__file__).resolve().parents[2]


def prepare_layout(root: Path = ROOT) -> Path:
    """Move legacy local files without rewriting settings or merging two states."""
    moves = [(root / name, root / "config" / name) for name in
             ("config.yaml", "device.yaml", "config.yaml.savesync.bak", "config.yaml.bak")]
    moves += [(root / name, root / "data" / name) for name in ("backups", "logs", "state")]
    if (root / ".savesync.lock").exists():
        raise RuntimeError("Найден .savesync.lock. Завершите старый SaveSync перед переносом настроек.")
    for source, target in moves:
        if source.exists() and target.exists():
            raise RuntimeError(f"Есть две версии данных: {source} и {target}. Перенос остановлен без перезаписи.")
    for directory in (root / "config", root / "data"):
        directory.mkdir(parents=True, exist_ok=True)
    for source, target in moves:
        if source.exists():
            source.rename(target)
            if target.name in {"config.yaml.savesync.bak", "config.yaml.bak"}:
                archive_config(target)
    return root / "config" / "config.yaml"


def managed_data_path(config_dir: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if config_dir.resolve() == ROOT / "config":
        if path.is_absolute():
            try:
                relative = path.relative_to(ROOT)
            except ValueError:
                return path
            if relative.parts and relative.parts[0] in {"logs", "backups", "state", ".savesync.lock"}:
                return ROOT / "data" / relative
            return path
        # Keep legacy config values valid, including configs received from another device.
        if path.parts and path.parts[0] in {"logs", "backups", "state", ".savesync.lock"}:
            return (ROOT / "data" / path).resolve()
        return (ROOT / path).resolve()
    return path if path.is_absolute() else (config_dir / path).resolve()
