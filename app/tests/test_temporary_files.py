from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core.backup import BackupManager
from core.file_filter import FileSelector
from core.local_transport import LocalTransport
from core.sync_engine import SyncEngine
import test_empty_directories


class TemporaryFileTests(unittest.TestCase):
    setUp = test_empty_directories.EmptyDirectoryTests.setUp
    transports = test_empty_directories.EmptyDirectoryTests.transports
    sync = test_empty_directories.EmptyDirectoryTests.sync

    def test_orphaned_bg3_upload_is_backed_up_and_folder_removed_on_both_transports(self):
        folder = "Иван-01712619610__Пустошь - 4ч 01м"
        for sftp in (False, True):
            for suffix in (".savesync.tmp", ".syncmysaves.tmp", ".tmp"):
                with self.subTest(sftp=sftp, suffix=suffix):
                    path = folder + "/Пустошь - 4ч 01м.lsv" + suffix
                    for root in (self.local, self.remote):
                        (root / path).parent.mkdir(parents=True)
                        (root / path).write_bytes(b"partial save")
                    self.engine.backup_before_overwrite = False
                    with self.transports(sftp) as (left, right):
                        stats = self.sync(left, right, left_name="SteamOS")
                        again = self.sync(left, right)
                    self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 0, 0))
                    self.assertEqual((again.copied, again.deleted, again.failed), (0, 0, 0))
                    for root in (self.local, self.remote):
                        self.assertFalse((root / folder).exists())
                        self.assertTrue(root.is_dir())
                    manifest_path = sorted((self.root / "backups").glob("*/bg3/temporary_files/manifest.json"))[-1]
                    manifest = json.loads(manifest_path.read_text())
                    self.assertEqual(len(manifest["sides"]), 2)
                    for side in manifest["sides"]:
                        self.assertEqual(len(side["files"]), 1)
                        record = side["files"][0]
                        self.assertEqual(record["path"], path)
                        self.assertEqual((manifest_path.parent / record["stored"]).read_bytes(), b"partial save")
                    self.assertEqual(stats.final_paths, set())

    def test_disabled_deletions_and_dry_run_preserve_orphan_and_make_no_backup(self):
        path = self.local / "orphan/save.lsv.savesync.tmp"
        path.parent.mkdir()
        path.write_bytes(b"partial")
        with self.transports(True) as (left, right):
            self.assertEqual(self.engine.sync_game("bg3", "BG3", left, right).failed, 0)
            self.engine.dry_run = True
            self.assertEqual(self.sync(left, right).failed, 0)
        self.assertEqual(path.read_bytes(), b"partial")
        self.assertFalse((self.root / "backups").exists())

    def test_existing_saves_filtered_targets_and_unrelated_tmp_files_are_preserved(self):
        self.engine.temp_suffix = ".syncmysaves.tmp"
        paths = ("local/save.lsv.savesync.tmp", "local/abandoned.lsv.savesync.tmp", "remote/save.lsv.savesync.tmp",
                 "filtered/save.bin.savesync.tmp", "other/game.tmp")
        for path in paths:
            (self.local / path).parent.mkdir(parents=True, exist_ok=True)
            (self.local / path).write_bytes(b"keep")
        (self.local / "local/save.lsv").write_bytes(b"save")
        (self.remote / "remote").mkdir()
        (self.remote / "remote/save.lsv").write_bytes(b"save")
        with self.transports(True) as (left, right):
            result = self.sync(left, right, selector=FileSelector(include_glob=("*.lsv",)))
        self.assertEqual((result.copied, result.failed), (2, 0))
        for path in paths:
            self.assertEqual((self.local / path).read_bytes(), b"keep")
        self.assertFalse((self.root / "backups").exists())

    def test_backup_failure_preserves_all_orphans_and_directories(self):
        for root in (self.local, self.remote):
            (root / "orphan").mkdir()
            (root / "orphan/save.lsv.savesync.tmp").write_bytes(b"partial")
        with self.transports(True) as (left, right), patch.object(
                self.engine.backup_manager, "backup_temporary_files", side_effect=OSError("full disk")):
            result = self.sync(left, right)
        self.assertEqual(result.failed, 1)
        for root in (self.local, self.remote):
            self.assertEqual((root / "orphan/save.lsv.savesync.tmp").read_bytes(), b"partial")

    def test_changed_upload_or_appearing_save_after_backup_stops_all_removals(self):
        for change in ("content", "target"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                local, remote = root / "local", root / "remote"
                local.mkdir()
                remote.mkdir()
                path = "save.lsv.savesync.tmp"
                for side in (local, remote):
                    (side / path).write_bytes(b"old")
                manager = BackupManager(root / "backups")
                engine = SyncEngine(Mock(), False, 1, True, False, ".tmp", manager)
                original = manager.backup_temporary_files

                def mutate(*args):
                    location = original(*args)
                    if change == "content":
                        before = (remote / path).stat()
                        (remote / path).write_bytes(b"new")
                        os.utime(remote / path, (before.st_atime, before.st_mtime))
                    else:
                        (remote / "save.lsv").write_bytes(b"new save")
                    return location

                with patch.object(manager, "backup_temporary_files", side_effect=mutate):
                    result = engine.sync_game("bg3", "BG3", LocalTransport(local), LocalTransport(remote),
                                              delete_missing_files=True)
                self.assertEqual(result.failed, 1)
                self.assertEqual((local / path).read_bytes(), b"old")
                self.assertTrue((remote / path).is_file())

    def test_corrupt_backup_is_not_published_and_original_is_preserved(self):
        path = "save.lsv.savesync.tmp"
        (self.local / path).write_bytes(b"original")
        with self.transports() as (left, right):
            original = left.open_read
            reads = 0

            def corrupt(name):
                nonlocal reads
                if name == path:
                    reads += 1
                    if reads == 2:
                        return io.BytesIO(b"modified")
                return original(name)

            with patch.object(left, "open_read", side_effect=corrupt):
                result = self.sync(left, right)
        self.assertEqual(result.failed, 1)
        self.assertEqual((self.local / path).read_bytes(), b"original")
        self.assertFalse(list((self.root / "backups").glob("*/bg3/temporary_files/manifest.json")))

    def test_symlink_with_temporary_suffix_is_preserved(self):
        target = self.root / "outside.lsv"
        target.write_bytes(b"save")
        path = self.local / "save.lsv.savesync.tmp"
        try:
            path.symlink_to(target)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.transports() as (left, right):
            self.assertEqual(self.sync(left, right).failed, 0)
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_bytes(), b"save")

    def test_removal_failure_keeps_backup_and_retry_completes(self):
        for sftp in (False, True):
            with self.subTest(sftp=sftp):
                path = "orphan/save.lsv.savesync.tmp"
                (self.remote / path).parent.mkdir()
                (self.remote / path).write_bytes(b"partial")
                with self.transports(sftp) as (left, right):
                    with patch.object(right, "remove", side_effect=PermissionError("denied")):
                        self.assertEqual(self.sync(left, right).failed, 1)
                    self.assertEqual((self.remote / path).read_bytes(), b"partial")
                    manifests = list((self.root / "backups").glob("*/bg3/temporary_files/manifest.json"))
                    self.assertTrue(manifests)
                    self.assertEqual(self.sync(left, right).failed, 0)
                self.assertFalse((self.remote / "orphan").exists())


if __name__ == "__main__":
    unittest.main()
