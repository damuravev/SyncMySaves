from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from core.backup import BackupManager
from core.config_sync import sync_common_config
from core.file_filter import FileSelector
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

    def test_include_and_exclude_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left_dir, right_dir = root / "left", root / "right"
            left_dir.mkdir(); right_dir.mkdir()
            (left_dir / "keep.sav").write_text("yes", encoding="utf-8")
            (left_dir / "skip.tmp").write_text("no", encoding="utf-8")
            (left_dir / "excluded.sav").write_text("no", encoding="utf-8")
            selector = FileSelector.from_config({
                "include": {"glob": ["*.sav"]},
                "exclude": {"files": ["excluded.sav"]},
            })
            engine = SyncEngine(DummyLogger(), False, 1, True, True, ".tmp", BackupManager(root / "backups", 7))
            stats = engine.sync_game("g", "Game", LocalTransport(left_dir), LocalTransport(right_dir), selector=selector)
            self.assertEqual(stats.copied, 1)
            self.assertTrue((right_dir / "keep.sav").is_file())
            self.assertFalse((right_dir / "skip.tmp").exists())
            self.assertFalse((right_dir / "excluded.sav").exists())

    def test_progress_reports_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left_dir, right_dir = root / "left", root / "right"
            left_dir.mkdir(); right_dir.mkdir()
            (left_dir / "save.bin").write_bytes(b"x" * 1234)
            events = []
            engine = SyncEngine(DummyLogger(), False, 1, False, False, ".tmp",
                                BackupManager(root / "backups", 7), events.append)
            engine.sync_game("g", "Game", LocalTransport(left_dir), LocalTransport(right_dir))
            self.assertEqual(sum(event.get("bytes_delta", 0) for event in events), 1234)
            self.assertEqual(events[-1]["files_done"], 1)

    def test_common_config_download_creates_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_dir, shared_dir = root / "local", root / "shared"
            local_dir.mkdir(); shared_dir.mkdir()
            local_config = local_dir / "config.yaml"
            remote_config = shared_dir / "config.yaml"
            local_config.write_text("old", encoding="utf-8")
            remote_config.write_text("new", encoding="utf-8")
            now = time.time()
            os.utime(local_config, (now - 20, now - 20))
            os.utime(remote_config, (now, now))
            direction = sync_common_config(local_config, LocalTransport(shared_dir), "config.yaml", 1, False, DummyLogger())
            self.assertEqual(direction, "download")
            self.assertEqual(local_config.read_text(encoding="utf-8"), "new")
            self.assertEqual((local_dir / "config.yaml.savesync.bak").read_text(encoding="utf-8"), "old")


if __name__ == "__main__":
    unittest.main()
