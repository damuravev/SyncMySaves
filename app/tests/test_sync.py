from __future__ import annotations

import os
import hashlib
import io
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.backup import BackupManager
from core.comparison_cache import ComparisonCache
from core.config_sync import sync_common_config
from core.file_filter import FileSelector
from core.local_transport import LocalTransport
from core.sync_engine import SyncEngine
from core.sftp_transport import SftpTransport
from core.transport_factory import create_comparison_cache
from core.verifier import sha256_file


class DummyLogger:
    def info(self, *args, **kwargs): pass
    def warning(self, *args, **kwargs): pass
    def exception(self, *args, **kwargs): pass


class FilesystemSftpClient:
    """Минимальный SFTP-двойник поверх временной папки для интеграционных тестов."""

    def __init__(self, root: Path):
        self.root = root

    def _path(self, remote_path: str) -> Path:
        return self.root / remote_path.lstrip("/")

    def listdir_attr(self, remote_path: str):
        directory = self._path(remote_path)
        if not directory.is_dir():
            raise FileNotFoundError(remote_path)
        result = []
        for child in directory.iterdir():
            info = child.stat()
            result.append(SimpleNamespace(
                filename=child.name, st_mode=info.st_mode,
                st_size=info.st_size, st_mtime=info.st_mtime,
            ))
        return result

    def stat(self, remote_path: str):
        return self._path(remote_path).stat()

    def open(self, remote_path: str, mode: str):
        return self._path(remote_path).open(mode)

    def mkdir(self, remote_path: str):
        self._path(remote_path).mkdir()

    def remove(self, remote_path: str):
        self._path(remote_path).unlink()

    def rmdir(self, remote_path: str):
        self._path(remote_path).rmdir()

    def posix_rename(self, source: str, target: str):
        os.replace(self._path(source), self._path(target))

    rename = posix_rename

    def utime(self, remote_path: str, times):
        os.utime(self._path(remote_path), times)

    def close(self):
        pass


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
            last_copy = [event for event in events if event["phase"] == "copy"][-1]
            self.assertEqual(last_copy["files_done"], 1)
            self.assertEqual(last_copy["direction"], "локальное хранилище → общее хранилище")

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
            self.assertFalse((local_dir / "config.yaml.syncmysaves.bak").exists())
            versions = list((local_dir / "history").iterdir())
            self.assertEqual(len(versions), 1)
            self.assertEqual(versions[0].read_text(encoding="utf-8"), "old")

    def test_common_config_transfer_between_two_devices_does_not_copy_device_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device_a, device_b, shared = root / "device-a", root / "device-b", root / "shared"
            device_a.mkdir(); device_b.mkdir(); shared.mkdir()
            config_a = device_a / "config.yaml"
            config_b = device_b / "config.yaml"
            config_a.write_text("games: {new_game: {name: New Game}}\n", encoding="utf-8")
            config_b.write_text("games: {}\n", encoding="utf-8")
            (device_a / "device.yaml").write_text("secret: windows-key\n", encoding="utf-8")
            (device_b / "device.yaml").write_text("secret: deck-key\n", encoding="utf-8")
            now = time.time()
            os.utime(config_b, (now - 100, now - 100))
            os.utime(config_a, (now, now))

            remote = LocalTransport(shared)
            self.assertEqual(sync_common_config(config_a, remote, "config.yaml", 1, False, DummyLogger()), "upload")
            self.assertEqual(sync_common_config(config_b, remote, "config.yaml", 1, False, DummyLogger()), "download")

            self.assertEqual(config_b.read_text(encoding="utf-8"), config_a.read_text(encoding="utf-8"))
            self.assertEqual((device_a / "device.yaml").read_text(encoding="utf-8"), "secret: windows-key\n")
            self.assertEqual((device_b / "device.yaml").read_text(encoding="utf-8"), "secret: deck-key\n")
            self.assertEqual(sorted(path.name for path in shared.iterdir()), ["config.yaml"])
            self.assertFalse((shared / "config.yaml.syncmysaves.tmp").exists())
            self.assertEqual(sync_common_config(config_b, remote, "config.yaml", 1, False, DummyLogger()), "none")

    def test_common_config_round_trip_through_sftp_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_a, local_b, server = root / "a", root / "b", root / "server"
            local_a.mkdir(); local_b.mkdir(); server.mkdir()
            config_a = local_a / "config.yaml"
            config_b = local_b / "config.yaml"
            config_a.write_text("version: from-windows\n", encoding="utf-8")
            config_b.write_text("version: old-deck\n", encoding="utf-8")
            now = time.time()
            os.utime(config_b, (now - 100, now - 100))
            os.utime(config_a, (now, now))
            remote = SftpTransport(FilesystemSftpClient(server), "/saves/.syncmysaves")

            self.assertEqual(sync_common_config(config_a, remote, "config.yaml", 1, False, DummyLogger()), "upload")
            self.assertEqual(sync_common_config(config_b, remote, "config.yaml", 1, False, DummyLogger()), "download")
            self.assertEqual(config_b.read_text(encoding="utf-8"), "version: from-windows\n")
            self.assertEqual(
                (server / "saves" / ".syncmysaves" / "config.yaml").read_text(encoding="utf-8"),
                "version: from-windows\n",
            )
            self.assertFalse((server / "saves" / ".syncmysaves" / "config.yaml.syncmysaves.tmp").exists())


class ContentAndSnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.left_dir = self.root / "left"
        self.right_dir = self.root / "right"
        self.left_dir.mkdir()
        self.right_dir.mkdir()
        self.left = LocalTransport(self.left_dir)
        self.right = LocalTransport(self.right_dir)
        self.backups = self.root / "backups"
        self.engine = SyncEngine(DummyLogger(), False, 1, False, True, ".tmp",
                                 BackupManager(self.backups, 7))

    @staticmethod
    def write(root, path, content, mtime=1000):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        os.utime(target, (mtime, mtime))

    @staticmethod
    def contents(root):
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}

    def sync(self, **kwargs):
        return self.engine.sync_game("bg3", "BG3", self.left, self.right,
                                     left_name="Windows", right_name="общее хранилище", **kwargs)

    def use_sftp(self):
        self.right = SftpTransport(FilesystemSftpClient(self.root), "/right")

    def test_identical_files_with_different_dates_are_never_replaced(self):
        for sftp in (False, True):
            if sftp:
                self.use_sftp()
            for verify in (False, True):
                for dry_run in (False, True):
                    with self.subTest(sftp=sftp, verify=verify, dry_run=dry_run):
                        self.engine.verify_sha256 = verify
                        self.engine.dry_run = dry_run
                        for path, left_time, right_time in (("a.sav", 1000, 2000), ("b.sav", 2000, 1000)):
                            self.write(self.left_dir, path, b"same content", left_time)
                            self.write(self.right_dir, path, b"same content", right_time)
                        for _ in range(2):
                            stats = self.sync()
                            self.assertEqual((stats.copied, stats.skipped, stats.failed), (0, 2, 0))
                        self.assertFalse(self.backups.exists())
                        self.assertEqual((self.left_dir / "a.sav").stat().st_mtime, 1000)
                        self.assertEqual((self.right_dir / "a.sav").stat().st_mtime, 2000)

    def test_snapshot_captures_both_sides_before_additions_overwrites_and_deletions(self):
        self.use_sftp()
        folder = "Иван/Пустошь - 4ч 01м"
        for root in (self.left_dir, self.right_dir):
            self.write(root, f"{folder}/save.lsv", b"old save")
            self.write(root, f"{folder}/save.WebP", b"unchanged image")
            self.write(root, "other-slot/save.lsv", b"unchanged other slot")
            self.write(root, "other-slot/save.WebP", b"other image")
            self.write(root, "untouched-slot/save.lsv", b"untouched save")
            self.write(root, "untouched-slot/save.WebP", b"untouched image")
            self.write(root, "deleted-slot/save.WebP", b"deleted companion")
            self.write(root, f"{folder}/ignored.tmp", b"temporary")
            self.write(root, f"{folder}/excluded.txt", b"excluded")
        self.write(self.right_dir, f"{folder}/save.lsv", b"new save", 2000)
        self.write(self.left_dir, "other-slot/save.lsv", b"new local save", 2000)
        self.write(self.left_dir, f"{folder}/a-new.sav", b"new companion")
        self.write(self.right_dir, f"{folder}/a-remote.sav", b"remote companion")
        self.write(self.right_dir, "deleted-slot/save.lsv", b"to delete")
        originals = {"windows": self.contents(self.left_dir), "storage": self.contents(self.right_dir)}
        selector = FileSelector.from_config({"exclude": {"files": [f"{folder}/excluded.txt"]}})

        stats = self.sync(previous_paths={"deleted-slot/save.lsv"}, delete_missing_files=True, selector=selector)

        self.assertEqual((stats.copied, stats.deleted, stats.failed), (4, 1, 0))
        snapshots = list(self.backups.iterdir())
        self.assertEqual(len(snapshots), 1)
        for side, original in originals.items():
            prefixes = (folder + "/",) if side == "windows" else ("other-slot/", "deleted-slot/")
            expected = {p: content for p, content in original.items()
                        if p.startswith(prefixes) and not p.endswith(("ignored.tmp", "excluded.txt"))}
            self.assertEqual(self.contents(snapshots[0] / "bg3" / side), expected)
        self.assertEqual((snapshots[0] / "bg3/windows" / folder / "save.lsv").stat().st_mtime, 1000)
        self.assertEqual((self.left_dir / folder / "save.lsv").read_bytes(), b"new save")
        self.assertFalse((self.right_dir / "deleted-slot/save.lsv").exists())
        again = self.sync(previous_paths=stats.final_paths, delete_missing_files=True, selector=selector)
        self.assertEqual((again.copied, again.deleted, again.failed), (0, 0, 0))
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_changing_one_file_backs_up_unchanged_companions(self):
        for root in (self.left_dir, self.right_dir):
            self.write(root, "slot/save.lsv", b"old")
            self.write(root, "slot/save.WebP", b"image")
        self.write(self.left_dir, "slot/save.lsv", b"new", 2000)
        self.assertEqual(self.sync().copied, 1)
        first = next(self.backups.iterdir())
        self.assertEqual(self.contents(first / "bg3/storage"), {"slot/save.lsv": b"old", "slot/save.WebP": b"image"})
        self.write(self.left_dir, "slot/save.lsv", b"newer", 3000)
        self.assertEqual(self.sync().copied, 1)
        snapshots = list(self.backups.iterdir())
        self.assertEqual(len(snapshots), 2)
        second = next(path for path in snapshots if path != first)
        self.assertEqual(self.contents(second / "bg3/storage"), {"slot/save.lsv": b"new", "slot/save.WebP": b"image"})
        self.assertEqual((first / "bg3/storage/slot/save.lsv").read_bytes(), b"old")

    def test_only_changed_save_folder_is_read_for_backup(self):
        self.use_sftp()
        folder = "Profiles/Player/Savegames/Story/slot"
        for root in (self.left_dir, self.right_dir):
            self.write(root, f"{folder}/save.lsv", b"old")
            self.write(root, f"{folder}/save.WebP", b"image")
            self.write(root, f"{folder}/data/metadata.bin", b"nested companion")
            for number in range(20):
                self.write(root, f"{folder}{number}/save.lsv", b"unrelated save")
                self.write(root, f"{folder}{number}/save.WebP", b"unrelated image")
        self.write(self.left_dir, f"{folder}/save.lsv", b"new content", 2000)
        with patch.object(self.right, "open_read", wraps=self.right.open_read) as read:
            stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (1, 0))
        expected = {f"{folder}/save.lsv": b"old", f"{folder}/save.WebP": b"image",
                    f"{folder}/data/metadata.bin": b"nested companion"}
        self.assertEqual({call.args[0] for call in read.call_args_list}, set(expected))
        self.assertEqual(read.call_count, 3)
        snapshot = next(self.backups.iterdir()) / "bg3"
        self.assertEqual(self.contents(snapshot / "storage"), expected)
        self.assertFalse((snapshot / "windows").exists())

    def test_new_saves_do_not_back_up_existing_saves_on_either_side(self):
        self.use_sftp()
        for root in (self.left_dir, self.right_dir):
            self.write(root, "old-slot/save.lsv", b"unchanged")
            self.write(root, "old-slot/save.WebP", b"image")
            self.write(root, "old-root.sav", b"unchanged root save")
        self.write(self.left_dir, "new-local/save.lsv", b"local")
        self.write(self.left_dir, "new-local/save.WebP", b"local image")
        self.write(self.right_dir, "new-remote/save.lsv", b"remote")
        self.write(self.right_dir, "new-remote/save.WebP", b"remote image")
        self.write(self.left_dir, "new-root.sav", b"new root save")
        stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (5, 0))
        self.assertEqual(self.contents(self.left_dir), self.contents(self.right_dir))
        self.assertFalse(self.backups.exists())

    def test_root_file_backup_does_not_include_subfolder_saves(self):
        for root in (self.left_dir, self.right_dir):
            self.write(root, "save.dat", b"old")
            self.write(root, "index.dat", b"companion")
            self.write(root, "slot/save.lsv", b"unrelated")
        self.write(self.right_dir, "save.dat", b"new", 2000)
        stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (1, 0))
        snapshot = next(self.backups.iterdir()) / "bg3"
        self.assertEqual(self.contents(snapshot / "windows"), {"save.dat": b"old", "index.dat": b"companion"})
        self.assertFalse((snapshot / "storage").exists())

    def test_deleting_save_files_creates_one_complete_folder_backup(self):
        self.use_sftp()
        for root in (self.left_dir, self.right_dir):
            self.write(root, "untouched/save.lsv", b"unchanged")
        self.write(self.right_dir, "deleted/save.lsv", b"old save")
        self.write(self.right_dir, "deleted/save.WebP", b"old image")
        stats = self.sync(previous_paths={"deleted/save.lsv", "deleted/save.WebP"}, delete_missing_files=True)
        self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 2, 0))
        self.assertFalse((self.right_dir / "deleted").exists())
        self.assertTrue(self.right_dir.is_dir())
        self.assertEqual(len(list(self.backups.iterdir())), 1)
        snapshot = next(self.backups.iterdir()) / "bg3"
        self.assertEqual(self.contents(snapshot / "storage"),
                         {"deleted/save.lsv": b"old save", "deleted/save.WebP": b"old image"})
        self.assertFalse((snapshot / "windows").exists())

    def test_backup_failure_cancels_all_changes_and_removes_partial_snapshot(self):
        for root in (self.left_dir, self.right_dir):
            self.write(root, "a.sav", b"old")
            self.write(root, "z-companion.sav", b"unchanged")
        self.write(self.left_dir, "a.sav", b"new content", 2000)
        self.write(self.right_dir, "deleted.sav", b"to delete")
        before_left, before_right = self.contents(self.left_dir), self.contents(self.right_dir)
        original_read = self.right.open_read

        def failing_read(path):
            if path == "z-companion.sav":
                raise IOError("backup read failed")
            return original_read(path)

        with patch.object(self.right, "open_read", side_effect=failing_read):
            stats = self.sync(previous_paths={"deleted.sav"}, delete_missing_files=True)
        self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 0, 1))
        self.assertEqual(self.contents(self.left_dir), before_left)
        self.assertEqual(self.contents(self.right_dir), before_right)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_comparison_failure_cancels_deletion_and_copy(self):
        self.write(self.left_dir, "save.sav", b"old")
        self.write(self.right_dir, "save.sav", b"new", 2000)
        self.write(self.left_dir, "deleted.sav", b"keep on failure")
        with patch.object(self.right, "open_read", side_effect=IOError("read failed")):
            stats = self.sync(previous_paths={"deleted.sav"}, delete_missing_files=True)
        self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 0, 1))
        self.assertEqual((self.left_dir / "save.sav").read_bytes(), b"old")
        self.assertTrue((self.left_dir / "deleted.sav").exists())
        self.assertFalse(self.backups.exists())

    def test_dry_run_does_not_back_up_or_recopy_planned_deletions(self):
        self.engine.dry_run = True
        self.write(self.left_dir, "save.sav", b"old")
        self.write(self.right_dir, "save.sav", b"new", 2000)
        self.write(self.right_dir, "deleted.sav", b"delete")
        stats = self.sync(previous_paths={"deleted.sav"}, delete_missing_files=True)
        self.assertEqual((stats.copied, stats.deleted, stats.failed), (1, 1, 0))
        self.assertFalse(self.backups.exists())
        self.assertEqual((self.left_dir / "save.sav").read_bytes(), b"old")
        self.assertTrue((self.right_dir / "deleted.sav").exists())
        self.assertFalse((self.left_dir / "deleted.sav").exists())

    def test_backup_can_still_be_disabled(self):
        self.engine.backup_before_overwrite = False
        self.write(self.left_dir, "save.sav", b"old")
        self.write(self.right_dir, "save.sav", b"new", 2000)
        self.assertEqual(self.sync().copied, 1)
        self.assertFalse(self.backups.exists())

    def test_confirmed_matches_survive_restart_without_reading_either_file(self):
        self.use_sftp()
        state = self.root / "state"
        namespace = ["test", "left", "right"]
        self.write(self.left_dir, "save.sav", b"same", 1000)
        self.write(self.right_dir, "save.sav", b"same", 2000)
        first = self.sync(comparison_cache=ComparisonCache(state, namespace))
        self.assertEqual((first.copied, first.skipped, first.failed), (0, 1, 0))
        with patch.object(self.left, "open_read", side_effect=AssertionError("unexpected local read")), \
                patch.object(self.right, "open_read", side_effect=AssertionError("unexpected SFTP read")):
            second = self.sync(comparison_cache=ComparisonCache(state, namespace))
        self.assertEqual((second.copied, second.skipped, second.failed), (0, 1, 0))
        self.assertFalse(self.backups.exists())

    def test_cache_invalidates_when_either_side_changes(self):
        self.use_sftp()
        for side in (self.left_dir, self.right_dir):
            for content in (b"diff", b"different size"):
                with self.subTest(side=side.name, content=content):
                    self.write(self.left_dir, "save.sav", b"same", 1000)
                    self.write(self.right_dir, "save.sav", b"same", 2000)
                    state = self.root / "state"
                    namespace = [side.name, content.decode()]
                    self.sync(comparison_cache=ComparisonCache(state, namespace))
                    self.write(side, "save.sav", content, 3000)
                    stats = self.sync(comparison_cache=ComparisonCache(state, namespace))
                    self.assertEqual((stats.copied, stats.failed), (1, 0))
                    self.assertEqual((self.left_dir / "save.sav").read_bytes(), content)
                    self.assertEqual((self.right_dir / "save.sav").read_bytes(), content)

    def test_metadata_only_match_is_not_recorded_as_confirmed_equality(self):
        self.write(self.left_dir, "save.sav", b"same", 1000)
        self.write(self.right_dir, "save.sav", b"same", 1000)
        cache = ComparisonCache(self.root / "state", ["test"])
        self.sync(comparison_cache=cache)
        self.assertEqual(cache.entries, {})

    def test_corrupt_cache_falls_back_to_content_comparison(self):
        self.write(self.left_dir, "save.sav", b"same", 1000)
        self.write(self.right_dir, "save.sav", b"same", 2000)
        for content in ("invalid JSON", "[]", '{"version": 1, "equal": []}'):
            with self.subTest(content=content):
                cache = ComparisonCache(self.root / "state", ["test"])
                cache.path.parent.mkdir(parents=True, exist_ok=True)
                cache.path.write_text(content, encoding="utf-8")
                with patch.object(self.right, "open_read", wraps=self.right.open_read) as read:
                    stats = self.sync(comparison_cache=ComparisonCache(self.root / "state", ["test"]))
                self.assertEqual((stats.skipped, stats.failed), (1, 0))
                read.assert_called_once_with("save.sav")

    def test_dry_run_does_not_write_comparison_cache(self):
        self.engine.dry_run = True
        self.write(self.left_dir, "save.sav", b"same", 1000)
        self.write(self.right_dir, "save.sav", b"same", 2000)
        cache = ComparisonCache(self.root / "state", ["test"])
        self.assertEqual(self.sync(comparison_cache=cache).skipped, 1)
        self.assertFalse(cache.path.exists())

    def test_cache_write_failure_does_not_cancel_sync(self):
        self.write(self.left_dir, "save.sav", b"same", 1000)
        self.write(self.right_dir, "save.sav", b"same", 2000)
        cache = ComparisonCache(self.root / "state", ["test"])
        with patch.object(cache, "save", side_effect=OSError("read-only cache")):
            stats = self.sync(comparison_cache=cache)
        self.assertEqual((stats.skipped, stats.failed), (1, 0))


class SftpReadTests(unittest.TestCase):
    def test_hash_reads_complete_content_using_bounded_prefetch(self):
        content = b"save data" * 200000
        remote_file = io.BytesIO(content)
        remote_file.prefetch = Mock()
        sftp = Mock()
        sftp.open.return_value = remote_file
        sftp.stat.return_value = SimpleNamespace(st_size=len(content))
        transport = SftpTransport(sftp, "/saves")
        self.assertEqual(sha256_file(transport, "slot.sav"), hashlib.sha256(content).hexdigest())
        remote_file.prefetch.assert_called_once_with(file_size=len(content), max_concurrent_requests=64)
        self.assertTrue(remote_file.closed)

    def test_prefetch_setup_failure_closes_remote_handle(self):
        remote_file = io.BytesIO(b"save")
        remote_file.prefetch = Mock(side_effect=IOError("prefetch failed"))
        sftp = Mock()
        sftp.open.return_value = remote_file
        sftp.stat.return_value = SimpleNamespace(st_size=4)
        with self.assertRaises(IOError):
            sha256_file(SftpTransport(sftp, "/saves"), "slot.sav")
        self.assertTrue(remote_file.closed)


class ComparisonCacheScopeTests(unittest.TestCase):
    def test_cache_is_scoped_to_both_paths_and_sftp_endpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = {"paths": {"sftp_sync_root": "/saves"},
                        "sftp": {"host": "server-a", "port": 22, "username": "user"}}
            config = SimpleNamespace(platform="windows", storage_mode="sftp",
                                     local_sync_root=str(root / "shared"), section=settings.__getitem__)
            game = SimpleNamespace(game_id="bg3", local_path=str(root / "saves"))
            original = create_comparison_cache(config, game, root).path
            for section, key, value in (("sftp", "host", "server-b"), ("sftp", "port", 2222),
                                         ("sftp", "username", "other"), ("paths", "sftp_sync_root", "/other")):
                with self.subTest(key=key):
                    old = settings[section][key]
                    settings[section][key] = value
                    self.assertNotEqual(create_comparison_cache(config, game, root).path, original)
                    settings[section][key] = old
            game.local_path = str(root / "other-saves")
            self.assertNotEqual(create_comparison_cache(config, game, root).path, original)
            config.storage_mode = "local"
            local = create_comparison_cache(config, game, root).path
            self.assertNotEqual(local, original)
            config.local_sync_root = str(root / "other-shared")
            self.assertNotEqual(create_comparison_cache(config, game, root).path, local)


if __name__ == "__main__":
    unittest.main()
