from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class ProgressWriter:
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.started = time.monotonic()
        self.transfer_started: float | None = None
        self.transfer_elapsed = 0.0
        self.bytes_transferred = 0
        self.game_index = 0
        self.game_count = 0

    def set_game(self, index: int, count: int) -> None:
        self.game_index = index
        self.game_count = count

    def __call__(self, event: dict[str, Any]) -> None:
        now = time.monotonic()
        copying = event.get("phase") == "copy" and event.get("transfer_active", bool(event.get("bytes_delta", 0)))
        if copying:
            if self.transfer_started is None:
                self.transfer_started = now
        elif self.transfer_started is not None:
            self.transfer_elapsed += now - self.transfer_started
            self.transfer_started = None
        delta = int(event.pop("bytes_delta", 0))
        self.bytes_transferred += delta
        elapsed = max(self.transfer_elapsed +
                      (now - self.transfer_started if self.transfer_started is not None else 0.0), 0.001)
        payload = {
            "updated_at": time.time(),
            "game_index": self.game_index,
            "game_count": self.game_count,
            "bytes_transferred": self.bytes_transferred,
            "speed_bps": self.bytes_transferred / elapsed,
            **event,
        }
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        except OSError:
            pass
