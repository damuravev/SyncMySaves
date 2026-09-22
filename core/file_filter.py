from __future__ import annotations

import fnmatch
import re
import unicodedata
from dataclasses import dataclass
from typing import Any


def _strings(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (unicodedata.normalize("NFC", value),)
    if isinstance(value, (list, tuple)):
        return tuple(unicodedata.normalize("NFC", str(item)) for item in value)
    raise ValueError("Фильтр файлов должен быть строкой или списком строк.")


@dataclass(frozen=True)
class FileSelector:
    include_files: tuple[str, ...] = ()
    include_glob: tuple[str, ...] = ()
    include_regex: tuple[re.Pattern[str], ...] = ()
    exclude_files: tuple[str, ...] = ()
    exclude_glob: tuple[str, ...] = ()
    exclude_regex: tuple[re.Pattern[str], ...] = ()

    @classmethod
    def from_config(cls, settings: dict[str, Any] | None) -> "FileSelector":
        settings = settings or {}
        include = settings.get("include", {}) or {}
        exclude = settings.get("exclude", {}) or {}
        if not isinstance(include, dict) or not isinstance(exclude, dict):
            raise ValueError("filters.include и filters.exclude должны быть YAML-объектами.")
        return cls(
            include_files=tuple(p.replace("\\", "/") for p in _strings(include.get("files"))),
            include_glob=_strings(include.get("glob")),
            include_regex=tuple(re.compile(p) for p in _strings(include.get("regex"))),
            exclude_files=tuple(p.replace("\\", "/") for p in _strings(exclude.get("files"))),
            exclude_glob=_strings(exclude.get("glob")),
            exclude_regex=tuple(re.compile(p) for p in _strings(exclude.get("regex"))),
        )

    @staticmethod
    def _matches(path: str, files: tuple[str, ...], globs: tuple[str, ...], regexes: tuple[re.Pattern[str], ...]) -> bool:
        return path in files or any(fnmatch.fnmatchcase(path, pattern) for pattern in globs) or any(r.search(path) for r in regexes)

    def allows(self, path: str) -> bool:
        path = unicodedata.normalize("NFC", path.replace("\\", "/"))
        has_include = bool(self.include_files or self.include_glob or self.include_regex)
        if has_include and not self._matches(path, self.include_files, self.include_glob, self.include_regex):
            return False
        return not self._matches(path, self.exclude_files, self.exclude_glob, self.exclude_regex)
