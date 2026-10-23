from __future__ import annotations

import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from core.backup import BackupManager
from core.config_history import archive_config, cleanup_config_history
from core.config_sync import sync_common_config
from core.errors import ConfigError
from core.local_transport import LocalTransport
from core.retention import backup_retention_days
from core.yaml_edit import read_yaml, save_config
from sync_my_saves import main
from manage_games import main as manage_games


class RetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config.yaml"
        self.config.write_text("games: {}\n", encoding="utf-8")
        logger = patch("sync_my_saves.setup_logging", return_value=Mock())
        logger.start()
        self.addCleanup(logger.stop)
        self.console = io.StringIO()
        stdout = patch("sys.stdout", self.console)
        stdout.start()
        self.addCleanup(stdout.stop)

    def version(self, days: int, prefix="config") -> Path:
        history = self.root / "history"
        history.mkdir(exist_ok=True)
        stamp = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d_%H%M%S_%f")
        path = history / f"{prefix}_{stamp}.yaml"
        path.write_text("old config\n", encoding="utf-8")
        return path

    def snapshot(self, root, days):
        stamp = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d_%H%M%S_%f")
        snapshot = root / stamp
        (snapshot / "game/windows").mkdir(parents=True)
        (snapshot / "game/windows/save.sav").write_bytes(b"old save")
        return snapshot

    def test_default_and_invalid_retention(self):
        self.assertEqual(backup_retention_days({}), 30)
        self.assertEqual(backup_retention_days({"backup": {"retention_days": 7}}), 7)
        self.assertEqual(backup_retention_days({"backup": {"retention_days": 0}}), 0)
        self.assertEqual(backup_retention_days({"backup": {"retention_days": 60}},
                                              {"backup": {"directory": "private"}}), 60)
        self.assertEqual(backup_retention_days({"backup": {"retention_days": 7}},
                                              {"backup": {"retention_days": 60}}), 60)
        for value in (-1, True, 1.5, "30", None):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                backup_retention_days({"backup": {"retention_days": value}})

    def test_device_edit_uses_shared_history_retention_without_duplicating_it_locally(self):
        self.config.write_text("backup: {retention_days: 60}\ngames: {game: {name: Game}}\n")
        device = self.root / "device.yaml"
        device.write_text("runtime: {platform: windows}\n"
                          "games: {game: {path: 'C:/Saves', enabled: true}}\n")
        recent = self.version(45, "device")
        expired = self.version(61, "device")
        with patch("sys.argv", ["manage_games", "--config", str(self.config), "--game-id", "game", "--disable"]):
            self.assertEqual(manage_games(), 0)
        self.assertTrue(recent.exists())
        self.assertFalse(expired.exists())
        self.assertNotIn("backup", read_yaml(device))

    def test_history_rotation_uses_archive_date_and_preserves_unrelated_files(self):
        expired = self.version(31)
        recent = self.version(29)
        device = self.version(31, "device")
        unrelated = self.root / "history" / "notes.yaml"
        unrelated.write_text("keep")
        os.utime(recent, (1000, 1000))
        cleanup_config_history(self.config)
        self.assertFalse(expired.exists())
        self.assertFalse(device.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unrelated.exists())

    def test_archiving_ancient_config_starts_a_new_retention_period(self):
        os.utime(self.config, (1000, 1000))
        archived = archive_config(self.config)
        cleanup_config_history(self.config)
        self.assertEqual(archived.read_bytes(), self.config.read_bytes())

    def test_edit_uses_configured_retention_and_preserves_legacy_copy(self):
        expired, recent = self.version(8), self.version(6)
        legacy = self.config.with_name("config.yaml.syncmysaves.bak")
        legacy.write_text("legacy config")
        data = read_yaml(self.config)
        data["backup"] = {"retention_days": 7}
        save_config(self.config, data)
        self.assertFalse(expired.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(legacy.exists())
        self.assertNotIn("legacy config", [p.read_text() for p in (self.root / "history").iterdir()])

    def test_config_sync_rotates_history_even_when_config_is_unchanged(self):
        remote = self.root / "shared"
        remote.mkdir()
        target = remote / "config.yaml"
        target.write_bytes(self.config.read_bytes())
        os.utime(target, (self.config.stat().st_mtime, self.config.stat().st_mtime))
        expired = self.version(8)
        self.assertEqual(sync_common_config(self.config, LocalTransport(remote), "config.yaml",
                                           1, True, Mock(), retention_days=7), "none")
        self.assertTrue(expired.exists())
        self.assertEqual(sync_common_config(self.config, LocalTransport(remote), "config.yaml",
                                           1, False, Mock(), retention_days=7), "none")
        self.assertFalse(expired.exists())

    def test_backup_default_rotates_only_expired_snapshots(self):
        manager = BackupManager(self.root / "backups")
        manager.root.mkdir()
        old = self.snapshot(manager.root, 365)
        recent = self.snapshot(manager.root, 29)
        manager.cleanup()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_cli_config_only_rotates_backups_and_history_but_dry_run_preserves_them(self):
        (self.root / "shared").mkdir()
        self.config.write_text(
            "runtime: {platform: windows}\nstorage: {mode: local}\n"
            f"paths: {{local_sync_root: '{self.root / 'shared'}'}}\nconfig_sync: {{enabled: true}}\n"
            "backup: {retention_days: 7}\ngames: {game: {windows: saves}}\n",
            encoding="utf-8")
        (self.root / "device.yaml").write_text("{}\n")
        expired = self.version(8)
        snapshot = self.snapshot(self.root / "backups", 365)
        argv = ["sync_my_saves", "--config", str(self.config), "--config-sync-only"]
        with patch("sys.argv", argv + ["--dry-run"]):
            self.assertEqual(main(), 0)
        self.assertTrue(expired.exists())
        self.assertTrue(snapshot.exists())
        with patch("sys.argv", argv):
            self.assertEqual(main(), 0)
        self.assertFalse(expired.exists())
        self.assertFalse(snapshot.exists())

    def test_cleanup_recognizes_all_actual_backup_formats(self):
        from core.backup import DuplicateSnapshot
        root = self.root / "backups"
        manager = BackupManager(root)
        transport = LocalTransport(self.root)
        files = {"config.yaml": transport.file_info("config.yaml")}
        regular = manager.backup_game("game", {"windows": (transport, files)}).parent
        unicode_copy = manager.backup_duplicates("game", [DuplicateSnapshot("Windows", transport, {}, {}, {"é", "e\u0301"})]).parents[1]
        temporary_copy = manager.backup_temporary_files("game", [DuplicateSnapshot("SteamOS", transport, {}, {}, set())]).parents[1]
        old_regular = root / "20200101_000000_000001"
        old_unicode = root / "20200101_000000_000002"
        old_temporary = root / "20200101_000000_000003"
        regular.rename(old_regular)
        unicode_copy.rename(old_unicode)
        temporary_copy.rename(old_temporary)
        manager.cleanup()
        self.assertFalse(old_regular.exists())
        self.assertFalse(old_unicode.exists())
        self.assertFalse(old_temporary.exists())

    def test_first_install_downloads_even_an_epoch_dated_server_catalogue(self):
        shared = self.root / "shared"
        shared.mkdir()
        remote = shared / "config.yaml"
        remote.write_text("games: {existing: {name: Game}}\n")
        os.utime(remote, (0, 0))
        os.utime(self.config, (0, 0))
        before = remote.read_bytes()
        direction = sync_common_config(self.config, LocalTransport(shared), "config.yaml", 2, False, Mock())
        self.assertEqual(direction, "download")
        self.assertEqual(remote.read_bytes(), before)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse((self.root / ".syncmysaves-migration.json").exists())

    def test_unrecognized_backup_directories_and_files_survive(self):
        root = self.root / "backups"
        old = self.snapshot(root, 365)
        notes = root / "my-old-backup"
        notes.mkdir()
        (notes / "keep.txt").write_text("personal")
        stamp = (datetime.now() - timedelta(days=365)).strftime("%Y%m%d_%H%M%S_%f")
        impostor = root / stamp.replace(stamp[-6:], "123456")
        impostor.mkdir()
        (impostor / "notes.txt").write_text("personal")
        invalid = root / "20269999_123456_123456"
        invalid.mkdir()
        pending = root / ".pending-interrupted"
        pending.mkdir()
        for file in (notes, impostor, invalid, pending):
            os.utime(file, (1000, 1000))
        BackupManager(root).cleanup()
        self.assertFalse(old.exists())
        self.assertTrue(all(file.exists() for file in (notes, impostor, invalid, pending)))

    def test_backup_cleanup_does_not_traverse_links(self):
        root = self.root / "backups"
        snapshot = self.snapshot(root, 365)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "save.sav").write_text("keep")
        link = snapshot / "game/windows/link"
        try:
            link.symlink_to(outside, target_is_directory=True)
            (root / "20200101_000000_000000").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Создание символических ссылок недоступно")
        BackupManager(root).cleanup()
        self.assertTrue(snapshot.exists())
        self.assertEqual((outside / "save.sav").read_text(), "keep")
        alias = self.root / "alias"
        alias.symlink_to(root, target_is_directory=True)
        link.unlink()
        BackupManager(alias).cleanup()
        self.assertTrue(snapshot.exists())

    def test_history_only_recognizes_current_yaml_versions(self):
        expired = self.version(365)
        history = expired.parent
        names = ("notes_20200101_000000_000000.yaml", "config.yaml_20200101_000000_000000.bak",
                 "config_20209999_000000_000000.yaml", "device_20200101_000000_000000.yaml.bak")
        for name in names:
            (history / name).write_text("keep")
        cleanup_config_history(self.config)
        self.assertFalse(expired.exists())
        self.assertTrue(all((history / name).exists() for name in names))

    def test_history_links_and_permission_errors_do_not_remove_data(self):
        old = self.version(365)
        target = self.root / "outside.yaml"
        target.write_text("keep")
        link = old.parent / "device_20200101_000000_000000.yaml"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("Создание символических ссылок недоступно")
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == old:
                raise PermissionError("Нет доступа")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            cleanup_config_history(self.config)
        self.assertTrue(old.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "keep")
        alias = self.root / "other"
        alias.mkdir()
        (alias / "history").symlink_to(old.parent, target_is_directory=True)
        cleanup_config_history(alias / "config.yaml")
        self.assertTrue(old.exists())

    def test_existing_migration_artifacts_do_not_block_normal_cleanup(self):
        shared = self.root / "shared"
        shared.mkdir()
        self.config.write_text("config_sync: {enabled: false}\ngames: {}\n")
        (self.root / "device.yaml").write_text(
            "runtime: {platform: windows}\nstorage: {mode: local}\n"
            f"paths: {{local_sync_root: '{shared}'}}\nbackup: {{retention_days: 7}}\ngames: {{}}\n")
        artifacts = [self.root / ".syncmysaves-migration.json", shared / ".savesync"]
        (shared / ".syncmysaves").mkdir()
        artifacts.append(shared / ".syncmysaves/migration-v1")
        for artifact in artifacts:
            artifact.write_text("broken old marker")
        expired, recent = self.version(8), self.version(6)
        old = self.snapshot(self.root / "backups", 365)
        new = self.snapshot(self.root / "backups", 6)
        with patch("sys.argv", ["run", "--config", str(self.config)]):
            self.assertEqual(main(), 0)
        self.assertFalse(expired.exists())
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(new.exists())
        self.assertTrue(all(file.read_text() == "broken old marker" for file in artifacts))

    def test_downloaded_retention_is_used_before_any_history_cleanup(self):
        shared = self.root / "shared/.syncmysaves"
        shared.mkdir(parents=True)
        self.config.write_text("config_sync: {enabled: true}\nbackup: {retention_days: 7}\ngames: {}\n")
        (self.root / "device.yaml").write_text(
            "runtime: {platform: windows}\nstorage: {mode: local}\n"
            f"paths: {{local_sync_root: '{shared.parent}'}}\ngames: {{}}\n")
        (shared / "config.yaml").write_text("config_sync: {enabled: true}\nbackup: {retention_days: 60}\ngames: {}\n")
        os.utime(self.config, (0, 0))
        retained, expired = self.version(45), self.version(61)
        with patch("sys.argv", ["run", "--config", str(self.config), "--config-sync-only"]):
            self.assertEqual(main(), 0)
        self.assertTrue(retained.exists())
        self.assertFalse(expired.exists())

    def test_cli_reloads_downloaded_config_with_default_path(self):
        self.config.write_text(
            "runtime: {platform: windows}\nstorage: {mode: local}\n"
            f"paths: {{local_sync_root: '{self.root / 'shared'}'}}\nconfig_sync: {{enabled: true}}\n"
            "games: {game: {windows: saves}}\n", encoding="utf-8")
        (self.root / "device.yaml").write_text("{}\n")
        shared = self.root / "shared/.syncmysaves"
        shared.mkdir(parents=True)
        (shared / "config.yaml").write_text(self.config.read_text() + "backup: {retention_days: 60}\n")
        os.utime(self.config, (1000, 1000))
        with patch("sys.argv", ["sync_my_saves", "--config-sync-only"]), \
                patch("sync_my_saves.prepare_layout", return_value=self.config):
            self.assertEqual(main(), 0)
        self.assertEqual(read_yaml(self.config)["backup"]["retention_days"], 60)
