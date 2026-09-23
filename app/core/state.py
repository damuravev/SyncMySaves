from __future__ import annotations

import json
from pathlib import Path


class StateStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, platform: str, game_id: str) -> Path:
        return self.directory / f"{platform}_{game_id}.json"

    def load_paths(self, platform: str, game_id: str) -> set[str]:
        path = self._path(platform, game_id)
        if not path.is_file():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return {str(item) for item in data.get("paths", [])}
        except (OSError, ValueError, TypeError):
            return set()

    def save_paths(self, platform: str, game_id: str, paths: set[str]) -> None:
        target = self._path(platform, game_id)
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps({"paths": sorted(paths)}, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
