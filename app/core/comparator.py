from __future__ import annotations

from .models import ActionType, FileInfo, SyncAction


def build_plan(left: dict[str, FileInfo], right: dict[str, FileInfo], tolerance: float) -> list[SyncAction]:
    actions: list[SyncAction] = []
    for path in sorted(set(left) | set(right)):
        l = left.get(path)
        r = right.get(path)
        if l and not r:
            actions.append(SyncAction(ActionType.COPY_LEFT_TO_RIGHT, path, "только в левом источнике", l, None))
        elif r and not l:
            actions.append(SyncAction(ActionType.COPY_RIGHT_TO_LEFT, path, "только в правом источнике", r, None))
        elif l and r:
            delta = l.mtime - r.mtime
            if delta > tolerance:
                actions.append(SyncAction(ActionType.COPY_LEFT_TO_RIGHT, path, "версия в левом источнике новее", l, r))
            elif delta < -tolerance:
                actions.append(SyncAction(ActionType.COPY_RIGHT_TO_LEFT, path, "версия в правом источнике новее", r, l))
            elif l.size != r.size:
                # При одинаковом времени, но разном размере, выбираем файл с более точным mtime.
                direction = ActionType.COPY_LEFT_TO_RIGHT if l.mtime >= r.mtime else ActionType.COPY_RIGHT_TO_LEFT
                source, destination = (l, r) if direction == ActionType.COPY_LEFT_TO_RIGHT else (r, l)
                actions.append(SyncAction(direction, path, "размер отличается при близком времени", source, destination))
            else:
                actions.append(SyncAction(ActionType.NONE, path, "совпадает", l, r))
    return actions
