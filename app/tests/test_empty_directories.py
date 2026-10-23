from __future__ import annotations

import tempfile
import unittest
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from core.backup import BackupManager
from core.comparison_cache import ComparisonCache
from core.file_filter import FileSelector
from core.local_transport import LocalTransport
from core.normalized_transport import NormalizedTransport
from core.sftp_transport import SftpTransport
from core.sync_engine import SyncEngine
from test_sftp_transport import sftp_session


class EmptyDirectoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.local = self.root / "local"
        self.storage = self.root / "storage"
        self.remote = self.storage / "bg3"
        self.local.mkdir()
        self.remote.mkdir(parents=True)
        (self.storage / "other-game/empty").mkdir(parents=True)
        self.engine = SyncEngine(Mock(), False, 1, True, True, ".tmp",
                                 BackupManager(self.root / "backups", 7))

    @contextmanager
    def transports(self, sftp=False):
        left = LocalTransport(self.local, require_existing_root=True)
        if sftp:
            with sftp_session(self.storage) as client:
                yield left, SftpTransport(client, "/bg3")
        else:
            yield left, LocalTransport(self.remote, require_existing_root=True)

    def sync(self, left, right, **kwargs):
        return self.engine.sync_game("bg3", "BG3", left, right,
                                     delete_missing_files=True, **kwargs)

    def test_two_file_save_is_backed_up_then_directories_are_removed_on_both_sides(self):
        for sftp in (False, True):
            for deleted_locally in (False, True):
                with self.subTest(sftp=sftp, deleted_locally=deleted_locally):
                    paths = {"Player/Сохранение/save.lsv", "Player/Сохранение/save.WebP"}
                    source = self.local if deleted_locally else self.remote
                    (source / "Player/Сохранение").mkdir(parents=True)
                    for path in paths:
                        (source / path).write_bytes(path.encode())
                    with self.transports(sftp) as (left, right):
                        cache = ComparisonCache(self.root / "state", [sftp, deleted_locally])
                        self.assertEqual(self.sync(left, right, comparison_cache=cache).copied, 2)
                        for path in paths:
                            (source / path).unlink()
                        stats = self.sync(left, right, previous_paths=paths, comparison_cache=cache)
                    self.assertEqual((stats.deleted, stats.failed, stats.final_paths), (2, 0, set()))
                    self.assertFalse((self.local / "Player").exists())
                    self.assertFalse((self.remote / "Player").exists())
                    for path in paths:
                        copies = list((self.root / "backups").glob(f"*/bg3/*/{path}"))
                        self.assertTrue(copies)
                        self.assertTrue(all(copy.read_bytes() == path.encode() for copy in copies))
                    self.assertTrue(self.local.is_dir())
                    self.assertTrue(self.remote.is_dir())
                    self.assertTrue((self.storage / "other-game/empty").is_dir())

    def test_old_empty_folders_are_cleaned_without_previous_state_or_file_changes(self):
        for sftp in (False, True):
            with self.subTest(sftp=sftp):
                for root in (self.local, self.remote):
                    (root / "old/nested/empty").mkdir(parents=True)
                with self.transports(sftp) as (left, right), \
                        patch.object(left, "scan", wraps=left.scan) as scan:
                    stats = self.sync(left, right)
                self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 0, 0))
                self.assertEqual(scan.call_count, 1)
                self.assertFalse((self.local / "old").exists())
                self.assertFalse((self.remote / "old").exists())

    def test_disabled_deletions_and_dry_run_preserve_empty_directories(self):
        for root in (self.local, self.remote):
            (root / "empty").mkdir()
        with self.transports() as (left, right):
            self.engine.sync_game("bg3", "BG3", left, right)
            self.engine.dry_run = True
            self.sync(left, right)
        self.assertTrue((self.local / "empty").is_dir())
        self.assertTrue((self.remote / "empty").is_dir())

    def test_filtered_hidden_and_temporary_files_are_preserved(self):
        for sftp in (False, True):
            with self.subTest(sftp=sftp):
                for root in (self.local, self.remote):
                    for path in ("filtered/keep.bin", "hidden/.keep", "temp/save.tmp", "legacy/save.savesync.tmp"):
                        (root / path).parent.mkdir(exist_ok=True)
                        (root / path).write_bytes(b"keep")
                    (root / "filtered/empty").mkdir()
                with self.transports(sftp) as (left, right):
                    stats = self.sync(left, right, selector=FileSelector(include_glob=("*.lsv",)))
                self.assertEqual(stats.failed, 0)
                for root in (self.local, self.remote):
                    self.assertFalse((root / "filtered/empty").exists())
                    self.assertEqual(len(list(root.rglob("*.*"))), 4)

    def test_new_file_appearing_after_scan_prevents_directory_removal(self):
        for sftp in (False, True):
            with self.subTest(sftp=sftp):
                (self.remote / "raced").mkdir(exist_ok=True)
                with self.transports(sftp) as (left, right):
                    original = right.remove_empty_directory

                    def create_then_remove(path):
                        (self.remote / path / "new.sav").write_bytes(b"new")
                        return original(path)

                    with patch.object(right, "remove_empty_directory", side_effect=create_then_remove):
                        stats = self.sync(left, right)
                self.assertEqual(stats.failed, 0)
                self.assertEqual((self.remote / "raced/new.sav").read_bytes(), b"new")
                (self.remote / "raced/new.sav").unlink()

    def test_copy_destination_is_protected_from_cleanup(self):
        (self.local / "active").mkdir()
        (self.local / "active/save.lsv").write_bytes(b"save")
        (self.remote / "active").mkdir()
        with self.transports() as (left, right), \
                patch.object(right, "remove_empty_directory", side_effect=AssertionError("active directory")):
            stats = self.sync(left, right)
        self.assertEqual((stats.copied, stats.failed), (1, 0))
        self.assertEqual((self.remote / "active/save.lsv").read_bytes(), b"save")

    def test_cleanup_is_skipped_after_backup_copy_delete_or_scan_failure(self):
        for operation in ("backup", "copy", "delete", "scan"):
            with self.subTest(operation=operation), self.transports() as (left, right):
                (self.remote / "save.lsv").write_bytes(b"save")
                target, method = {
                    "backup": (self.engine.backup_manager, "backup_game"),
                    "copy": (self.engine, "_copy"),
                    "delete": (right, "remove"),
                    "scan": (right, "scan"),
                }[operation]
                previous = {"save.lsv"} if operation in ("backup", "delete") else set()
                with patch.object(target, method, side_effect=OSError("test failure")), \
                        patch.object(left, "remove_empty_directory") as cleanup_left, \
                        patch.object(right, "remove_empty_directory") as cleanup_right:
                    stats = self.sync(left, right, previous_paths=previous)
                self.assertEqual(stats.failed, 1)
                cleanup_left.assert_not_called()
                cleanup_right.assert_not_called()

    def test_cleanup_permission_failure_is_reported_and_can_be_retried(self):
        (self.remote / "denied").mkdir()
        with self.transports() as (left, right):
            with patch.object(right, "remove_empty_directory", side_effect=PermissionError("denied")):
                self.assertEqual(self.sync(left, right).failed, 1)
            self.assertEqual(self.sync(left, right).failed, 0)
        self.assertFalse((self.remote / "denied").exists())

    def test_sftp_generic_failure_on_empty_directory_is_reported_and_cache_is_invalidated(self):
        (self.remote / "empty").mkdir()
        with self.transports(True) as (_, right):
            right.scan()
            with patch.object(right.sftp, "rmdir", side_effect=OSError("Failure")):
                with self.assertRaises(OSError):
                    right.remove_empty_directory("empty")
            self.assertTrue(right.remove_empty_directory("empty"))
            self.assertNotIn("/bg3/empty", right._directories)
            self.assertFalse(right.remove_empty_directory("empty"))
            with right.open_write("empty/save.lsv") as file:
                file.write(b"recreated")
        self.assertEqual((self.remote / "empty/save.lsv").read_bytes(), b"recreated")

    def test_root_and_parent_paths_cannot_be_removed(self):
        with self.transports(True) as transports:
            for transport in transports:
                for path in ("", ".", "..", "../other-game", "/bg3", "folder/../..", "folder\\.."):
                    with self.subTest(path=path, transport=type(transport).__name__), self.assertRaises(ValueError):
                        transport.remove_empty_directory(path)
        self.assertTrue(self.local.is_dir())
        self.assertTrue(self.remote.is_dir())

    def test_unicode_directory_aliases_are_cleaned_using_exact_names(self):
        raw = Mock()
        nfc = "Селунитский аванпост"
        nfd = unicodedata.normalize("NFD", nfc)
        raw.last_scan_directories = {"", nfc, nfd, nfc + "/empty", nfd + "/empty"}
        raw.remove_empty_directory.return_value = True
        transport = NormalizedTransport(raw, ".tmp", "общее хранилище")
        removed = list(transport.prune_empty_directories({nfc + "/save.lsv"}))
        self.assertEqual(set(removed), {nfc + "/empty", nfd + "/empty"})
        raw.reset_mock()
        self.assertEqual(set(transport.prune_empty_directories(set())), raw.last_scan_directories - {""})

    def test_local_directory_symlink_is_not_followed_or_removed(self):
        target = self.root / "outside/empty"
        target.mkdir(parents=True)
        link = self.local / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.transports() as (left, right):
            self.assertEqual(self.sync(left, right).failed, 0)
        self.assertTrue(link.is_symlink())
        self.assertTrue(target.is_dir())
