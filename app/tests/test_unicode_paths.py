from __future__ import annotations

import io
import tempfile
import unittest
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

from core.backup import BackupManager
from core.comparison_cache import ComparisonCache
from core.file_filter import FileSelector
from core.models import FileInfo
from core.sync_engine import SyncEngine
from core.transport import Transport


def nfd(path):
    return unicodedata.normalize("NFD", path)


class ExactNameTransport(Transport):
    """Model distinct NFC/NFD files even on a normalization-insensitive test host."""

    def __init__(self):
        self.files = {}
        self.reads = []

    def put(self, path, content, mtime=1000):
        self.files[path] = (content, mtime)

    def scan(self, subdir=""):
        return {p: FileInfo(p, len(data), mtime) for p, (data, mtime) in self.files.items()}

    def exists(self, path):
        return path in self.files

    def open_read(self, path):
        self.reads.append(path)
        return io.BytesIO(self.files[path][0])

    @contextmanager
    def open_write(self, path):
        with io.BytesIO() as file:
            yield file
            self.put(path, file.getvalue())

    def make_parent_dirs(self, path):
        pass

    def replace(self, source, target):
        self.files[target] = self.files.pop(source)

    def remove(self, path):
        self.files.pop(path, None)

    def set_mtime(self, path, mtime):
        self.files[path] = (self.files[path][0], mtime)

    def close(self):
        pass


class UnicodePathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.left, self.right = ExactNameTransport(), ExactNameTransport()
        self.logger = Mock()
        self.engine = SyncEngine(self.logger, False, 1, True, True, ".tmp",
                                 BackupManager(self.root / "backups", 7))
        self.path = "Иван__Селунитский аванпост/Селунитский аванпост.lsv"

    def sync(self, **kwargs):
        return self.engine.sync_game("bg3", "BG3", self.left, self.right,
                                     left_name="SteamOS", right_name="общее хранилище", **kwargs)

    def cache(self):
        return ComparisonCache(self.root / "state", ["test endpoints"])

    def test_fourteen_unicode_aliases_are_not_downloaded_on_repeated_runs(self):
        for number in range(7):
            for extension in ("lsv", "WebP"):
                path = f"Иван-{number}__Темный склеп/Темный склеп.{extension}"
                self.left.put(path, b"same", 1000)
                self.right.put(path, b"same", 2000)
                self.right.put(nfd(path), b"same", 2000)
        before_left, before_right = dict(self.left.files), dict(self.right.files)
        for run in range(2):
            self.left.reads.clear()
            self.right.reads.clear()
            stats = self.sync(comparison_cache=self.cache())
            self.assertEqual((stats.copied, stats.skipped, stats.failed), (0, 14, 0))
            self.assertEqual(len(stats.final_paths), 14)
            if run == 1:
                self.assertEqual(self.left.reads + self.right.reads, [])
        self.assertEqual(self.left.files, before_left)
        self.assertEqual(self.right.files, before_right)
        self.assertFalse((self.root / "backups").exists())

    def test_overwrite_preserves_each_sides_actual_filename_and_backup(self):
        for source, destination in ((self.left, self.right), (self.right, self.left)):
            with self.subTest(source=source):
                self.left.files.clear()
                self.right.files.clear()
                source.put(self.path, b"new", 2000)
                destination.put(nfd(self.path), b"old", 1000)
                companion = nfd(self.path.replace(".lsv", ".WebP"))
                destination.put(companion, b"image")
                source.put(self.path.replace(".lsv", ".WebP"), b"image")
                stats = self.sync()
                self.assertEqual((stats.copied, stats.failed), (1, 0))
                self.assertEqual(destination.files[nfd(self.path)], (b"new", 2000))
                self.assertNotIn(self.path, destination.files)
                snapshot = sorted((self.root / "backups").iterdir())[-1]
                side = "storage" if destination is self.right else "steamos"
                self.assertEqual((snapshot / "bg3" / side / self.path).read_bytes(), b"old")
                self.assertEqual((snapshot / "bg3" / side / self.path.replace(".lsv", ".WebP")).read_bytes(), b"image")
                self.assertEqual(self.sync().copied, 0)

    def test_new_file_uses_existing_directory_spelling(self):
        self.left.put(self.path, b"same")
        self.right.put(nfd(self.path), b"same")
        new_path = self.path.rsplit("/", 1)[0] + "/new.sav"
        self.left.put(new_path, b"new")
        self.assertEqual(self.sync().copied, 1)
        self.assertIn(nfd(new_path), self.right.files)
        self.assertNotIn(new_path, self.right.files)
        self.assertEqual(self.sync().copied, 0)

    def test_equal_destination_aliases_are_updated_together(self):
        self.left.put(self.path, b"new", 2000)
        self.right.put(self.path, b"old")
        self.right.put(nfd(self.path), b"old")
        stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (1, 0))
        self.assertEqual(self.right.files[self.path], (b"new", 2000))
        self.assertEqual(self.right.files[nfd(self.path)], (b"new", 2000))
        again = self.sync()
        self.assertEqual((again.copied, again.failed), (0, 0))

    def test_different_alias_contents_stop_before_any_mutation(self):
        self.left.put("unrelated-new.sav", b"new")
        self.right.put(self.path, b"AAA", 1000)
        self.right.put(nfd(self.path), b"BBB", 1000)
        before = dict(self.right.files)
        stats = self.sync()
        self.assertEqual((stats.copied, stats.failed), (0, 1))
        self.assertEqual(self.right.files, before)
        self.assertIsNone(stats.final_paths)
        self.assertFalse((self.root / "backups").exists())

    def test_changed_alias_invalidates_cached_duplicate_hash(self):
        self.left.put(self.path, b"same")
        self.right.put(self.path, b"same")
        self.right.put(nfd(self.path), b"same")
        self.assertEqual(self.sync(comparison_cache=self.cache()).failed, 0)
        self.right.put(nfd(self.path), b"diff", 2000)
        stats = self.sync(comparison_cache=self.cache())
        self.assertEqual((stats.copied, stats.failed), (0, 1))
        self.assertEqual(self.right.files[self.path][0], b"same")
        self.assertEqual(self.right.files[nfd(self.path)][0], b"diff")

    def test_previous_state_with_both_spellings_does_not_delete_existing_save(self):
        self.left.put(self.path, b"same")
        self.right.put(nfd(self.path), b"same")
        stats = self.sync(previous_paths={self.path, nfd(self.path)}, delete_missing_files=True)
        self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 0, 0))
        self.assertEqual(stats.final_paths, {self.path})

    def test_real_deletion_removes_all_equal_aliases_once_with_backup(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        stats = self.sync(previous_paths={nfd(self.path)}, delete_missing_files=True)
        self.assertEqual((stats.copied, stats.deleted, stats.failed), (0, 1, 0))
        self.assertEqual(self.right.files, {})
        snapshot = next((self.root / "backups").iterdir())
        self.assertEqual((snapshot / "bg3/storage" / self.path).read_bytes(), b"save")

    def test_filters_match_unicode_forms_and_ignore_excluded_collisions(self):
        self.left.put(self.path, b"same")
        self.right.put(nfd(self.path), b"same")
        self.right.put("другой.sav", b"A")
        self.right.put(nfd("другой.sav"), b"B")
        selector = FileSelector.from_config({"include": {"files": [nfd(self.path)]}})
        stats = self.sync(selector=selector)
        self.assertEqual((stats.copied, stats.skipped, stats.failed), (0, 1, 0))
        self.assertEqual(stats.final_paths, {self.path})


if __name__ == "__main__":
    unittest.main()
