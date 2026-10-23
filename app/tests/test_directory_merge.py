from __future__ import annotations

import errno
import json
import posixpath
import stat
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from core.backup import BackupManager
from core.file_filter import FileSelector
from core.models import FileInfo
from core.local_transport import LocalTransport
from core.sftp_transport import SftpTransport
from core.sync_engine import SyncEngine
from test_sftp_transport import sftp_session
from test_unicode_paths import ExactNameTransport, nfd


class ExactTree(ExactNameTransport):
    """Exact names even on a host whose filesystem equates NFC and NFD."""

    def __init__(self):
        super().__init__()
        self.dirs = {""}
        self.opaque = set()

    def put(self, path, content, mtime=1000):
        self.make_parent_dirs(path)
        super().put(path, content, mtime)

    def make_parent_dirs(self, path):
        parent = posixpath.dirname(path)
        while parent:
            self.dirs.add(parent)
            parent = posixpath.dirname(parent)

    def scan(self, subdir=""):
        self.last_scan_directories = set(self.dirs)
        self.last_scan_opaque_paths = set(self.opaque)
        return super().scan(subdir)

    def file_info(self, path):
        if path not in self.files:
            return None
        data, mtime = self.files[path]
        return FileInfo(path, len(data), mtime)

    def exists(self, path):
        return path in self.files or path in self.dirs or path in self.opaque

    def remove_empty_directory(self, path):
        self._check_directory_path(path)
        if path not in self.dirs:
            return False
        if any(p.startswith(path + "/") for p in set(self.files) | self.dirs | self.opaque):
            return False
        self.dirs.remove(path)
        return True


def attrs(tree, path):
    info = paramiko.SFTPAttributes()
    if path in tree.files:
        data, mtime = tree.files[path]
        info.st_mode, info.st_size, info.st_mtime = stat.S_IFREG | 0o600, len(data), mtime
    elif path in tree.dirs:
        info.st_mode, info.st_size, info.st_mtime = stat.S_IFDIR | 0o700, 0, 1000
    elif path in tree.opaque:
        info.st_mode, info.st_size, info.st_mtime = stat.S_IFLNK | 0o700, 0, 1000
    else:
        raise FileNotFoundError(errno.ENOENT, path)
    info.st_atime = info.st_mtime
    return info


class TreeHandle(paramiko.SFTPHandle):
    def __init__(self, tree, path):
        super().__init__()
        self.tree, self.path = tree, path

    def read(self, offset, length):
        return self.tree.files[self.path][0][offset:offset + length]

    def write(self, offset, data):
        old, mtime = self.tree.files[self.path]
        self.tree.put(self.path, old[:offset] + data + old[offset + len(data):], mtime)
        return paramiko.SFTP_OK

    def stat(self):
        return attrs(self.tree, self.path)


class TreeServer(paramiko.SFTPServerInterface):
    def __init__(self, server, root, **kwargs):
        super().__init__(server)
        self.tree = root

    def stat(self, path):
        try:
            return attrs(self.tree, path.lstrip("/"))
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE

    lstat = stat

    def list_folder(self, path):
        parent = path.strip("/")
        if parent not in self.tree.dirs:
            return paramiko.SFTP_NO_SUCH_FILE
        result = []
        for name in sorted((set(self.tree.files) | self.tree.dirs | self.tree.opaque) - {""}):
            if posixpath.dirname(name) == parent:
                info = attrs(self.tree, name)
                info.filename = posixpath.basename(name)
                result.append(info)
        return result

    def open(self, path, flags, attr):
        import os
        path = path.lstrip("/")
        if flags & os.O_WRONLY:
            self.tree.put(path, b"")
        if path not in self.tree.files:
            return paramiko.SFTP_NO_SUCH_FILE
        return TreeHandle(self.tree, path)

    def mkdir(self, path, attr):
        path = path.strip("/")
        if self.tree.exists(path):
            return paramiko.SFTP_FAILURE
        self.tree.make_parent_dirs(path + "/placeholder")
        return paramiko.SFTP_OK

    def rmdir(self, path):
        path = path.strip("/")
        if path not in self.tree.dirs:
            return paramiko.SFTP_NO_SUCH_FILE
        return paramiko.SFTP_OK if self.tree.remove_empty_directory(path) else paramiko.SFTP_FAILURE

    def remove(self, path):
        self.tree.remove(path.lstrip("/"))
        return paramiko.SFTP_OK

    def posix_rename(self, source, target):
        self.tree.replace(source.lstrip("/"), target.lstrip("/"))
        return paramiko.SFTP_OK

    def chattr(self, path, attr):
        self.tree.set_mtime(path.lstrip("/"), attr.st_mtime)
        return paramiko.SFTP_OK


class DirectoryMergeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.left, self.right = ExactTree(), ExactTree()
        self.backups = BackupManager(self.root / "backups")
        self.logger = Mock()
        self.engine = SyncEngine(self.logger, False, 1, True, True, ".tmp", self.backups)
        self.folder = "Иван__Селунитский аванпост"
        self.path = self.folder + "/Селунитский аванпост.lsv"

    @contextmanager
    def remote(self, sftp=False):
        if sftp:
            with patch("test_sftp_transport.FilesystemServer", TreeServer), sftp_session(self.right) as client:
                yield SftpTransport(client, "/")
        else:
            yield self.right

    def sync(self, right=None, **kwargs):
        return self.engine.sync_game("bg3", "BG3", self.left, right or self.right, **kwargs)

    def manifests(self):
        return sorted((self.root / "backups").glob("*/bg3/unicode_duplicates/manifest.json"))

    def test_empty_destination_and_new_names_keep_exact_spelling_in_both_directions(self):
        for sftp in (False, True):
            for reverse in (False, True):
                with self.subTest(sftp=sftp, reverse=reverse):
                    self.left, self.right = ExactTree(), ExactTree()
                    source, target = (self.right, self.left) if reverse else (self.left, self.right)
                    target.dirs.add(nfd(self.folder))
                    source.put(self.path, b"save")
                    new = nfd(self.folder + "/Новый/Файл.sav")
                    source.put(new, b"new")
                    source.put(nfd("Новый корень/новый.sav"), b"root")
                    with self.remote(sftp) as right:
                        self.assertEqual(self.sync(right).failed, 0)
                        self.assertEqual(self.sync(right).copied, 0)
                    self.assertNotIn(self.folder, target.dirs)
                    self.assertIn(nfd(self.folder) + "/Селунитский аванпост.lsv", target.files)
                    self.assertIn(new, target.files)
                    self.assertIn(nfd("Новый корень/новый.sav"), target.files)

    def test_new_siblings_follow_the_source_directory_after_its_duplicates_are_merged(self):
        self.left.put(nfd(self.folder) + "/a.lsv", b"save")
        self.left.put(self.folder + "/b.WebP", b"image")
        self.assertEqual(self.sync().failed, 0)
        self.assertEqual(self.right.dirs, {"", self.folder})
        self.assertIn(self.folder + "/b.WebP", self.right.files)

    def test_equal_and_split_duplicate_trees_are_merged_with_exact_recoverable_backup(self):
        for sftp in (False, True):
            with self.subTest(sftp=sftp):
                self.left, self.right = ExactTree(), ExactTree()
                self.right.put(self.path, b"save", 1000)
                self.right.put(nfd(self.path), b"save", 2000)
                companion = nfd(self.folder + "/Новый/save.WebP")
                self.right.put(companion, b"image", 3000)
                self.right.dirs.add(nfd(self.folder + "/Пустой"))
                before = dict(self.right.files)
                self.engine.backup_before_overwrite = False
                with self.remote(sftp) as right:
                    result = self.sync(right)
                    self.assertEqual(result.failed, 0)
                    self.assertEqual(self.sync(right).copied, 0)
                self.assertNotIn(nfd(self.folder), self.right.dirs)
                self.assertEqual(len(self.right.files), 2)
                self.assertEqual(self.right.files[self.path], (b"save", 2000))
                self.assertIn(self.folder + "/" + nfd("Новый") + "/save.WebP", self.right.files)
                manifest_path = self.manifests()[-1]
                manifest = json.loads(manifest_path.read_text())
                records = manifest["sides"][0]["files"]
                self.assertEqual({r["path"] for r in records}, set(before))
                for record in records:
                    self.assertEqual((manifest_path.parent / record["stored"]).read_bytes(), before[record["path"]][0])
                self.assertIn(nfd(self.folder + "/Пустой"), manifest["sides"][0]["directories"])

    def test_nested_duplicates_choose_consistent_existing_parent_and_keep_unique_files(self):
        self.right.put(self.folder + "/Глубокий/first.lsv", b"a")
        self.right.put(self.folder + "/" + nfd("Глубокий") + "/second.WebP", b"b")
        self.right.put(nfd(self.folder) + "/" + nfd("Глубокий") + "/third.sav", b"c")
        self.assertEqual(self.sync().failed, 0)
        self.assertEqual(set(self.right.files), {self.folder + "/Глубокий/" + f for f in ("first.lsv", "second.WebP", "third.sav")})
        self.assertNotIn(nfd(self.folder), self.right.dirs)

    def test_conflicting_data_stops_both_sides_before_backup_or_writes(self):
        self.left.put("unrelated.sav", b"new")
        self.right.put(self.path, b"AAA")
        self.right.put(nfd(self.path), b"BBB")
        before = dict(self.right.files)
        result = self.sync()
        self.assertEqual((result.copied, result.failed), (0, 1))
        self.assertIsNone(result.final_paths)
        self.assertEqual(before, self.right.files)
        self.assertFalse(self.manifests())

    def test_backup_failure_prevents_normal_transfers_and_merging(self):
        self.left.put("unrelated.sav", b"new")
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        before = dict(self.right.files)
        with patch.object(self.backups, "backup_duplicates", side_effect=OSError("denied")):
            result = self.sync()
        self.assertEqual((result.copied, result.failed), (0, 1))
        self.assertEqual(before, self.right.files)

    def test_dry_run_does_not_change_aliases_write_cache_or_make_backup(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        before = dict(self.right.files), set(self.right.dirs)
        self.engine.dry_run = True
        self.assertEqual(self.sync().failed, 0)
        self.assertEqual(before, (self.right.files, self.right.dirs))
        self.assertFalse(self.manifests())

    def test_excluded_temporary_and_opaque_contents_block_only_the_affected_tree(self):
        for special in ("excluded.bin", "partial.tmp", "old.savesync.tmp", "link"):
            with self.subTest(special=special):
                self.left, self.right = ExactTree(), ExactTree()
                self.right.put(self.path, b"save")
                self.right.put(nfd(self.path), b"save")
                path = nfd(self.folder) + "/" + special
                if special == "link":
                    self.right.opaque.add(path)
                else:
                    self.right.put(path, b"keep")
                result = self.sync(selector=FileSelector(exclude_files=(self.folder + "/excluded.bin",)))
                self.assertEqual(result.failed, 0)
                self.assertIn(nfd(self.path), self.right.files)
                self.assertIn(nfd(self.folder), self.right.dirs)
                self.assertFalse(self.manifests())

    def test_appearance_of_file_after_backup_stops_merge_before_any_mutation(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        original = self.backups.backup_duplicates

        def add_file(*args):
            result = original(*args)
            self.right.put(nfd(self.folder) + "/new.sav", b"new")
            return result

        with patch.object(self.backups, "backup_duplicates", side_effect=add_file):
            self.assertEqual(self.sync().failed, 1)
        self.assertEqual(len(self.right.files), 3)
        self.assertTrue(self.manifests())

    def test_failed_copy_keeps_all_original_files_and_backup_and_retry_completes(self):
        self.right.put(self.path, b"save")
        unique = nfd(self.folder) + "/unique.WebP"
        self.right.put(unique, b"image")
        before = dict(self.right.files)
        with patch.object(self.right, "replace", side_effect=OSError("rename failed")):
            self.assertEqual(self.sync().failed, 1)
        self.assertEqual(before, self.right.files)
        self.assertTrue(self.manifests())
        self.assertEqual(self.sync().failed, 0)
        self.assertNotIn(nfd(self.folder), self.right.dirs)

    def test_empty_duplicate_folders_are_merged_without_deletion_sync(self):
        self.right.dirs.update({self.folder, nfd(self.folder)})
        self.assertEqual(self.sync(delete_missing_files=False).failed, 0)
        self.assertEqual(self.right.dirs, {"", self.folder})
        self.assertTrue(self.manifests())

    def test_overwrite_uses_refreshed_aliases_after_merge_and_preserves_both_backups(self):
        for sftp in (False, True):
            with self.subTest(sftp=sftp):
                self.left, self.right = ExactTree(), ExactTree()
                self.left.put(nfd(self.path), b"new save", 3000)
                self.right.put(self.path, b"old", 1000)
                self.right.put(nfd(self.path), b"old", 2000)
                with self.remote(sftp) as right:
                    result = self.sync(right)
                    self.assertEqual((result.copied, result.failed), (1, 0))
                    self.assertEqual(self.sync(right).copied, 0)
                self.assertEqual(self.right.files, {self.path: (b"new save", 3000)})
                self.assertNotIn(nfd(self.folder), self.right.dirs)
                manifest_path = self.manifests()[-1]
                records = json.loads(manifest_path.read_text())["sides"][0]["files"]
                self.assertTrue(all((manifest_path.parent / r["stored"]).read_bytes() == b"old" for r in records))
                normal = list((self.root / "backups").glob("*/bg3/storage/" + self.path))
                self.assertTrue(normal)
                self.assertTrue(all(p.read_bytes() == b"old" for p in normal))

    def test_deletion_after_merge_removes_all_aliases_once_and_keeps_snapshot(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        result = self.sync(previous_paths={self.path}, delete_missing_files=True)
        self.assertEqual((result.deleted, result.failed, result.final_paths), (1, 0, set()))
        self.assertEqual(self.right.files, {})
        self.assertEqual(self.right.dirs, {""})
        self.assertTrue(self.manifests())

    def test_corrupt_merge_copy_is_detected_even_when_normal_verification_is_disabled(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.folder) + "/unique.WebP", b"image")
        before = dict(self.right.files)
        original = self.right.open_write

        @contextmanager
        def corrupt(path):
            with original(path) as file:
                yield file
            self.right.files[path] = (b"corrupt", 1000)

        self.engine.verify_sha256 = False
        with patch.object(self.right, "open_write", side_effect=corrupt):
            self.assertEqual(self.sync().failed, 1)
        self.assertEqual(before, self.right.files)
        self.assertTrue(self.manifests())

    def test_interrupted_duplicate_removal_is_recoverable_and_retry_finishes(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        original = self.right.remove

        def fail_removal(path):
            if path == nfd(self.path):
                raise OSError("remove failed")
            original(path)

        with patch.object(self.right, "remove", side_effect=fail_removal):
            self.assertEqual(self.sync().failed, 1)
        self.assertEqual(len(self.right.files), 2)
        self.assertTrue(self.manifests())
        self.assertEqual(self.sync().failed, 0)
        self.assertEqual(self.right.files, {self.path: (b"save", 1000)})

    def test_changed_content_during_mandatory_backup_leaves_no_partial_snapshot(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        original = self.backups.backup_duplicates

        def change_then_backup(*args):
            self.right.put(nfd(self.path), b"diff")
            return original(*args)

        with patch.object(self.backups, "backup_duplicates", side_effect=change_then_backup):
            self.assertEqual(self.sync().failed, 1)
        self.assertEqual(len(self.right.files), 2)
        self.assertEqual(self.right.files[self.path][0], b"save")
        self.assertFalse(self.manifests())
        self.assertEqual(list((self.root / "backups").iterdir()), [])

    def test_blocked_tree_does_not_prevent_merging_another_tree(self):
        self.right.put(self.path, b"save")
        self.right.put(nfd(self.path), b"save")
        self.right.opaque.add(nfd(self.folder) + "/link")
        other = "Другой слот"
        self.right.put(other + "/save.lsv", b"other")
        self.right.put(nfd(other) + "/save.lsv", b"other")
        self.assertEqual(self.sync().failed, 0)
        self.assertIn(nfd(self.folder), self.right.dirs)
        self.assertNotIn(nfd(other), self.right.dirs)
        self.assertTrue(self.manifests())

    def test_native_local_copy_keeps_empty_destination_and_original_new_name(self):
        source, target = self.root / "source", self.root / "target"
        source.mkdir()
        target.mkdir()
        source_path = source / nfd(self.path)
        source_path.parent.mkdir()
        source_path.write_bytes(b"save")
        (target / self.folder).mkdir()
        result = self.engine.sync_game("bg3", "BG3", LocalTransport(source), LocalTransport(target))
        self.assertEqual(result.failed, 0)
        files = LocalTransport(target).scan()
        self.assertEqual(set(files), {self.folder + "/" + nfd(posixpath.basename(self.path))})
