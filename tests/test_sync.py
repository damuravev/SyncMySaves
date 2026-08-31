from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.backup import BackupManager
from core.config_sync import sync_common_config
from core.file_filter import FileSelector
from core.local_transport import LocalTransport
from core.sync_engine import SyncEngine
from core.sftp_transport import SftpTransport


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
            self.assertEqual(events[-1]["files_done"], 1)
            self.assertEqual(events[-1]["direction"], "локальное хранилище → общее хранилище")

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
            self.assertFalse((shared / "config.yaml.savesync.tmp").exists())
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
            remote = SftpTransport(FilesystemSftpClient(server), "/saves/.savesync")

            self.assertEqual(sync_common_config(config_a, remote, "config.yaml", 1, False, DummyLogger()), "upload")
            self.assertEqual(sync_common_config(config_b, remote, "config.yaml", 1, False, DummyLogger()), "download")
            self.assertEqual(config_b.read_text(encoding="utf-8"), "version: from-windows\n")
            self.assertEqual(
                (server / "saves" / ".savesync" / "config.yaml").read_text(encoding="utf-8"),
                "version: from-windows\n",
            )
            self.assertFalse((server / "saves" / ".savesync" / "config.yaml.savesync.tmp").exists())


if __name__ == "__main__":
    unittest.main()
