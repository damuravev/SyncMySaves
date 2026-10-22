from __future__ import annotations

import io
import os
import tempfile
import time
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
        self.assertIn("legacy config", [p.read_text() for p in (self.root / "history").iterdir()])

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
        old, recent = manager.root / "old", manager.root / "recent"
        old.mkdir()
        recent.mkdir()
        stamp = time.time() - 31 * 86400
        os.utime(old, (stamp, stamp))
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
        snapshot = self.root / "backups" / "expired"
        snapshot.mkdir(parents=True)
        stamp = time.time() - 8 * 86400
        os.utime(snapshot, (stamp, stamp))
        argv = ["sync_my_saves", "--config", str(self.config), "--config-sync-only"]
        with patch("sys.argv", argv + ["--dry-run"]):
            self.assertEqual(main(), 0)
        self.assertTrue(expired.exists())
        self.assertTrue(snapshot.exists())
        with patch("sys.argv", argv):
            self.assertEqual(main(), 0)
        self.assertFalse(expired.exists())
        self.assertFalse(snapshot.exists())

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
