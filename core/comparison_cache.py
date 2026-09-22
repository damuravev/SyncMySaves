from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .models import FileInfo


class ComparisonCache:
    """Remember hash-confirmed equal pairs while both size/mtime signatures match."""

    def __init__(self, directory: Path, namespace: list):
        key = hashlib.sha256(json.dumps(namespace, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.path = directory / "comparisons" / f"{key}.json"
        self.entries: dict[str, list] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("equal"), dict):
                self.entries = data["equal"]
        except (OSError, ValueError):
            pass

    @staticmethod
    def _signature(left: FileInfo, right: FileInfo) -> list:
        return [left.size, left.mtime, right.size, right.mtime]

    def matches(self, path: str, left: FileInfo, right: FileInfo) -> bool:
        return self.entries.get(path) == self._signature(left, right)

    def remember(self, path: str, left: FileInfo, right: FileInfo) -> None:
        self.entries[path] = self._signature(left, right)

    def prune(self, left: dict[str, FileInfo], right: dict[str, FileInfo]) -> None:
        self.entries = {p: value for p, value in self.entries.items()
                        if p in left and p in right and self.matches(p, left[p], right[p])}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"version": 1, "equal": self.entries}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)
