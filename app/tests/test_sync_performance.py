from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from core.backup import BackupManager
from core.config_sync import sync_common_config
from core.local_transport import LocalTransport
from core.progress import ProgressWriter
from core.sync_engine import SyncEngine


class SyncPerformanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.left_dir, self.right_dir = self.root / "left", self.root / "right"
        self.left_dir.mkdir()
        self.right_dir.mkdir()
        self.left, self.right = LocalTransport(self.left_dir), LocalTransport(self.right_dir)
        self.engine = SyncEngine(Mock(), False, 1, True, False, ".tmp", BackupManager(self.root / "backups"))

    def sync(self):
        return self.engine.sync_game("game", "Game", self.left, self.right)

    def test_unchanged_game_needs_only_one_listing_per_side(self):
        for directory in (self.left_dir, self.right_dir):
            (directory / "save.sav").write_bytes(b"same")
            os.utime(directory / "save.sav", (1000, 1000))
        with patch.object(self.left, "scan", wraps=self.left.scan) as left_scan, \
                patch.object(self.right, "scan", wraps=self.right.scan) as right_scan:
            stats = self.sync()
        self.assertEqual((stats.skipped, stats.failed), (1, 0))
        self.assertEqual(stats.final_paths, {"save.sav"})
        self.assertEqual((left_scan.call_count, right_scan.call_count), (1, 1))

    def test_verified_copy_reads_source_once_in_both_directions(self):
        content = b"save data\x00" * 250000
        for download in (False, True):
            with self.subTest(download=download):
                for directory in (self.left_dir, self.right_dir):
                    (directory / "save.sav").unlink(missing_ok=True)
                source, destination = ((self.right, self.left) if download else (self.left, self.right))
                (source.root / "save.sav").write_bytes(content)
                with patch.object(source, "open_read", wraps=source.open_read) as read:
                    stats = self.sync()
                self.assertEqual((stats.copied, stats.failed), (1, 0))
                read.assert_called_once_with("save.sav")
                self.assertEqual((destination.root / "save.sav").read_bytes(), content)

    def test_corrupted_temporary_file_never_replaces_previous_save(self):
        (self.left_dir / "save.sav").write_bytes(b"new save")
        (self.right_dir / "save.sav").write_bytes(b"old")
        os.utime(self.right_dir / "save.sav", (1000, 1000))
        original_write = self.right.open_write

        @contextmanager
        def corrupt_write(path):
            with original_write(path) as file:
                yield file
            (self.right_dir / path).write_bytes(b"corrupted")

        with patch.object(self.right, "open_write", side_effect=corrupt_write):
            stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (0, 1))
        self.assertEqual((self.right_dir / "save.sav").read_bytes(), b"old")
        self.assertFalse((self.right_dir / "save.sav.tmp").exists())

    def test_source_truncated_after_scan_never_replaces_previous_save(self):
        (self.left_dir / "save.sav").write_bytes(b"new save")
        (self.right_dir / "save.sav").write_bytes(b"old")
        os.utime(self.right_dir / "save.sav", (1000, 1000))
        with patch.object(self.left, "open_read", return_value=io.BytesIO(b"short")):
            stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (0, 1))
        self.assertEqual((self.right_dir / "save.sav").read_bytes(), b"old")
        self.assertFalse((self.right_dir / "save.sav.tmp").exists())

    def test_common_config_does_not_scan_history_or_other_remote_files(self):
        config = self.left_dir / "config.yaml"
        config.write_text("games: {}\n")
        history = self.left_dir / "history"
        history.mkdir()
        (history / "unrelated.txt").write_text("history")
        with patch.object(LocalTransport, "scan", side_effect=AssertionError("recursive scan")):
            direction = sync_common_config(config, self.right, "config.yaml", 1, False, Mock())
        self.assertEqual(direction, "upload")
        self.assertEqual((self.right_dir / "config.yaml").read_bytes(), config.read_bytes())
        self.assertIsNone(self.right.file_info("missing.yaml"))
        self.assertIsNone(self.left.file_info("history"))

    def test_local_scan_keeps_nested_files_and_does_not_follow_directory_symlinks(self):
        nested = self.left_dir / "nested"
        nested.mkdir()
        (nested / "save.sav").write_bytes(b"nested save")
        if os.name != "nt":
            (nested / "loop").symlink_to(self.left_dir, target_is_directory=True)
            (self.left_dir / "alias.sav").symlink_to(nested / "save.sav")
        files = self.left.scan()
        expected = {"nested/save.sav"} | ({"alias.sav"} if os.name != "nt" else set())
        self.assertEqual(set(files), expected)
        self.assertEqual(files["nested/save.sav"].size, len(b"nested save"))

    def test_reported_transfer_speed_excludes_scanning_backup_and_verification(self):
        now = [0.0]
        with patch("core.progress.time.monotonic", side_effect=lambda: now[0]):
            progress = ProgressWriter(str(self.root / "progress.json"))
            progress({"phase": "copy", "transfer_active": True})
            now[0] = 2.0
            progress({"phase": "copy", "bytes_delta": 2000})
            progress({"phase": "verify"})
            now[0] = 102.0
            for phase in ("scan", "compare", "backup"):
                progress({"phase": phase})
            progress({"phase": "copy", "transfer_active": True})
            now[0] = 104.0
            progress({"phase": "copy", "bytes_delta": 2000})
            progress({"phase": "copy", "message": "Файл обработан"})
            now[0] = 204.0
            progress({"phase": "scan"})
        import json
        payload = json.loads((self.root / "progress.json").read_text())
        self.assertEqual(payload["bytes_transferred"], 4000)
        self.assertEqual(payload["speed_bps"], 1000)
