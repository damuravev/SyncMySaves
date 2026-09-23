from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .models import FileInfo
from .transport import Transport
from .verifier import sha256_file


class ComparisonCache:
    """Remember hash-confirmed equal pairs while both size/mtime signatures match."""

    def __init__(self, directory: Path, namespace: list):
        key = hashlib.sha256(json.dumps(namespace, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.path = directory / "comparisons" / f"{key}.json"
        self.entries: dict[str, list] = {}
        self.alias_hashes: dict[str, list] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("equal"), dict):
                self.entries = data["equal"]
                if isinstance(data.get("alias_hashes"), dict):
                    self.alias_hashes = data["alias_hashes"]
        except (OSError, ValueError):
            pass

    @staticmethod
    def _signature(left: FileInfo, right: FileInfo) -> list:
        return [left.size, left.mtime, right.size, right.mtime]

    def matches(self, path: str, left: FileInfo, right: FileInfo) -> bool:
        return self.entries.get(path) == self._signature(left, right)

    def remember(self, path: str, left: FileInfo, right: FileInfo) -> None:
        self.entries[path] = self._signature(left, right)

    def alias_hash(self, transport: Transport, side: str, path: str, info: FileInfo) -> str:
        key = json.dumps([side, path], ensure_ascii=False)
        entry = self.alias_hashes.get(key)
        if (isinstance(entry, list) and len(entry) == 3 and entry[:2] == [info.size, info.mtime]
                and isinstance(entry[2], str) and len(entry[2]) == 64):
            return entry[2]
        digest = sha256_file(transport, path)
        self.alias_hashes[key] = [info.size, info.mtime, digest]
        return digest

    def prune(self, left: dict[str, FileInfo], right: dict[str, FileInfo]) -> None:
        self.entries = {p: value for p, value in self.entries.items()
                        if p in left and p in right and self.matches(p, left[p], right[p])}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"version": 1, "equal": self.entries,
                                         "alias_hashes": self.alias_hashes}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)
