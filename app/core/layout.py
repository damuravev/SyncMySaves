from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def prepare_layout(root: Path = ROOT) -> Path:
    """Prepare the current layout without moving or deleting existing files."""
    for directory in (root / "config", root / "data"):
        directory.mkdir(parents=True, exist_ok=True)
    return root / "config" / "config.yaml"


def managed_data_path(config_dir: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if config_dir.resolve() == ROOT / "config":
        if path.is_absolute():
            try:
                relative = path.relative_to(ROOT)
            except ValueError:
                return path
            if relative.parts and relative.parts[0] in {"logs", "backups", "state", ".savesync.lock", ".syncmysaves.lock"}:
                return ROOT / "data" / relative
            return path
        # Keep legacy config values valid, including configs received from another device.
        if path.parts and path.parts[0] in {"logs", "backups", "state", ".savesync.lock", ".syncmysaves.lock"}:
            return (ROOT / "data" / path).resolve()
        return (ROOT / path).resolve()
    return path if path.is_absolute() else (config_dir / path).resolve()
