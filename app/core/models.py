from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True)
class FileInfo:
    relative_path: str
    size: int
    mtime: float


class ActionType(str, Enum):
    COPY_LEFT_TO_RIGHT = "copy_left_to_right"
    COPY_RIGHT_TO_LEFT = "copy_right_to_left"
    NONE = "none"


@dataclass(frozen=True)
class SyncAction:
    action: ActionType
    relative_path: str
    reason: str
    source: FileInfo | None = None
    destination: FileInfo | None = None
