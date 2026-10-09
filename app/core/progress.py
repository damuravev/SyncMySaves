from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable


ScanCallback = Callable[[dict[str, Any]], None]


def scan_summary(event: dict[str, Any], elapsed: float | None = None) -> str:
    done = int(event.get("scan_directories_done", 0))
    remaining = max(0, int(event.get("scan_directories_found", 0)) - done)
    files = int(event.get("scan_files_found", 0))
    elapsed = float(event.get("scan_elapsed_seconds", 0)) if elapsed is None else elapsed
    return f"Папок проверено: {done} · Ещё папок: {remaining} · Найдено файлов: {files} · {elapsed:.1f} с"


class ScanProgress:
    """Report discovered work without counting the tree in a second pass."""

    def __init__(self, callback: ScanCallback | None, subdir: str = ""):
        self.callback = callback
        self.started = time.time()
        self.last_reported: float | None = None
        self.path = subdir
        self.files = 0
        self.directories_found = 1
        self.directories_done = 0
        self.report(force=True)

    def directory_started(self, path: str, force: bool = False) -> None:
        self.path = path
        self.report(force=force)

    def directory_found(self) -> None:
        self.directories_found += 1

    def file_found(self) -> None:
        self.files += 1
        self.report()

    def directory_done(self) -> None:
        self.directories_done += 1
        self.report()

    def report(self, force: bool = False, complete: bool = False) -> None:
        if self.callback is None:
            return
        now = time.monotonic()
        if not force and self.last_reported is not None and now - self.last_reported < 0.25:
            return
        self.last_reported = now
        self.callback({
            "scan_path": self.path, "scan_entry_type": "directory", "scan_files_found": self.files,
            "scan_directories_found": self.directories_found, "scan_directories_done": self.directories_done,
            "scan_started_at": self.started, "scan_complete": complete,
        })

    def finish(self) -> None:
        self.report(force=True, complete=True)

    def fail(self, message: str) -> None:
        if self.callback is not None:
            self.callback({
                "scan_path": self.path, "scan_entry_type": "directory", "scan_files_found": self.files,
                "scan_directories_found": self.directories_found, "scan_directories_done": self.directories_done,
                "scan_started_at": self.started, "scan_complete": False,
                "scan_error": True, "message": message,
            })


SPEED_WINDOW_SECONDS = 5.0


def current_speed_bps(payload: dict[str, Any], now: float | None = None) -> float:
    """Recompute the sliding rate even when the worker is blocked or idle."""
    now = time.time() if now is None else now
    started = payload.get("speed_window_started_at")
    if started is None:
        return 0.0
    cutoff = now - SPEED_WINDOW_SECONDS
    recent_bytes = 0.0
    for start, end, size in payload.get("speed_samples", []):
        if end < cutoff or start > now:
            continue
        if end > start:
            overlap = max(0.0, min(end, now) - max(start, cutoff))
            recent_bytes += size * overlap / (end - start)
        elif cutoff <= end <= now:
            recent_bytes += size
    return recent_bytes / max(0.001, min(SPEED_WINDOW_SECONDS, now - started))


class ProgressWriter:
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.started = time.monotonic()
        self.transfer_started: float | None = None
        self.transfer_elapsed = 0.0
        self.bytes_transferred = 0
        self.game_index = 0
        self.game_count = 0
        self.speed_started: float | None = None
        self.sample_started: float | None = None
        self.samples: deque[tuple[float, float, int]] = deque()
        self.last_written: float | None = None
        self.last_identity = None
        self.payload: dict[str, Any] = {}

    def set_game(self, index: int, count: int) -> None:
        self.game_index = index
        self.game_count = count

    def __call__(self, event: dict[str, Any]) -> None:
        now = time.monotonic()
        copying = event.get("phase") == "copy" and event.get("transfer_active", bool(event.get("bytes_delta", 0)))
        if copying:
            if self.transfer_started is None:
                self.transfer_started = now
                self.sample_started = now
                if self.speed_started is None:
                    self.speed_started = now
        elif self.transfer_started is not None:
            self.transfer_elapsed += now - self.transfer_started
            self.transfer_started = None
        delta = max(0, int(event.get("bytes_delta", 0)))
        self.bytes_transferred += delta
        if delta:
            start = self.sample_started if self.sample_started is not None else now
            self.samples.append((start, now, delta))
            self.sample_started = now
        while self.samples and self.samples[0][1] < now - SPEED_WINDOW_SECONDS:
            self.samples.popleft()
        elapsed = max(self.transfer_elapsed +
                      (now - self.transfer_started if self.transfer_started is not None else 0.0), 0.001)
        wall_now = time.time()
        payload = {
            "updated_at": wall_now,
            "game_index": self.game_index,
            "game_count": self.game_count,
            "bytes_transferred": self.bytes_transferred,
            "speed_bps": self.bytes_transferred / elapsed,
            "average_speed_bps": self.bytes_transferred / elapsed,
            "transfer_elapsed_seconds": elapsed,
            "speed_window_started_at": (wall_now + self.speed_started - now
                                        if self.speed_started is not None else None),
            "speed_samples": [(wall_now + start - now, wall_now + end - now, size)
                              for start, end, size in self.samples],
            **{key: value for key, value in event.items() if key != "bytes_delta"},
        }
        payload["current_speed_bps"] = current_speed_bps(payload, wall_now)
        self.payload = payload
        if self.path is None:
            return
        identity = (event.get("phase"), event.get("path"), event.get("game"),
                    copying, event.get("files_done"), event.get("scan_complete"))
        final_chunk = (delta and event.get("file_bytes_total") is not None
                       and event.get("file_bytes_done") == event.get("file_bytes_total"))
        if (identity == self.last_identity and not final_chunk and self.last_written is not None
                and now - self.last_written < 0.25):
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
            self.last_written = now
            self.last_identity = identity
        except OSError:
            pass
