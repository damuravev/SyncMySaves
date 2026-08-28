from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from core.backup import BackupManager
from core.local_transport import LocalTransport
from core.sync_engine import SyncEngine


class DummyLogger:
    def info(self, *args, **kwargs): pass
    def warning(self, *args, **kwargs): pass
    def exception(self, *args, **kwargs): pass


class SyncTests(unittest.TestCase):
    def test_bidirectional_newest_wins_and_missing_is_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left_dir, right_dir = root / "left", root / "right"
            left_dir.mkdir(); right_dir.mkdir()
            (left_dir / "left_only.sav").write_text("L", encoding="utf-8")
            (right_dir / "right_only.sav").write_text("R", encoding="utf-8")
            (left_dir / "same.sav").write_text("old", encoding="utf-8")
            (right_dir / "same.sav").write_text("new", encoding="utf-8")
            now = time.time()
            os.utime(left_dir / "same.sav", (now - 100, now - 100))
            os.utime(right_dir / "same.sav", (now, now))

            engine = SyncEngine(DummyLogger(), False, 1, True, True, ".tmp", BackupManager(root / "backups", 7))
            stats = engine.sync_game("g", "Game", LocalTransport(left_dir), LocalTransport(right_dir))

            self.assertEqual(stats.failed, 0)
            self.assertEqual((right_dir / "left_only.sav").read_text(), "L")
            self.assertEqual((left_dir / "right_only.sav").read_text(), "R")
            self.assertEqual((left_dir / "same.sav").read_text(), "new")

    def test_deletion_propagates_only_with_previous_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left_dir, right_dir = root / "left", root / "right"
            left_dir.mkdir(); right_dir.mkdir()
            (right_dir / "deleted_on_left.sav").write_text("old", encoding="utf-8")
            engine = SyncEngine(DummyLogger(), False, 1, True, True, ".tmp", BackupManager(root / "backups", 7))
            stats = engine.sync_game(
                "g", "Game", LocalTransport(left_dir), LocalTransport(right_dir),
                previous_paths={"deleted_on_left.sav"}, delete_missing_files=True,
            )
            self.assertEqual(stats.failed, 0)
            self.assertEqual(stats.deleted, 1)
            self.assertFalse((right_dir / "deleted_on_left.sav").exists())


if __name__ == "__main__":
    unittest.main()
