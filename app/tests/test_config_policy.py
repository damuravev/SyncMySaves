from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from core.config import load_config, pin_legacy_device_settings
from core.config_sync import exchange_catalogue
from core.errors import TransportError
from core.yaml_edit import read_yaml
from sync_my_saves import main


class SharedPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.common = self.root / "config.yaml"
        self.device = self.root / "device.yaml"
        self.shared = self.root / "shared"
        self.shared.mkdir()

    def write_device(self, platform="windows", extra=""):
        self.device.write_text(f"runtime: {{platform: {platform}}}\nstorage: {{mode: local}}\n"
                               f"paths: {{local_sync_root: '{self.shared}'}}\ngames: {{}}\n" + extra)

    def test_migration_shares_logging_policy_and_retains_private_directories_and_comments(self):
        self.common.write_text("# My catalogue\nbackup: {retention_days: 60}\ngames: {}\n")
        self.write_device(extra="logging:\n  directory: private-logs\n"
                          "  level: DEBUG # diagnostics\n  retention_days: 45 # keep logs\n"
                          "  max_bytes: 2048\n  backup_count: 7\n"
                          "backup: {directory: private-backups}\n"
                          "notifications: {error: true}\n")
        original = self.device.read_text()
        os.utime(self.common, (1000, 1000))
        config = pin_legacy_device_settings(load_config(self.common))
        self.assertEqual(config.common_raw["logging"], {
            "level": "DEBUG", "retention_days": 45, "max_bytes": 2048, "backup_count": 7,
        })
        self.assertEqual(config.common_raw["backup"], {"retention_days": 60})
        self.assertEqual(config.device_raw["logging"], {"directory": "private-logs"})
        self.assertEqual(config.device_raw["backup"], {"directory": "private-backups"})
        self.assertTrue(config.device_raw["notifications"]["error"])
        for comment in ("# My catalogue", "# diagnostics", "# keep logs"):
            self.assertIn(comment, self.common.read_text())
        self.assertNotIn("private-", self.common.read_text())
        self.assertEqual(self.common.stat().st_mtime, 1000)
        self.assertIn(original, [p.read_text() for p in (self.root / "history").glob("device_*.yaml")])
        before = self.common.read_bytes(), self.device.read_bytes()
        pin_legacy_device_settings(config)
        self.assertEqual((self.common.read_bytes(), self.device.read_bytes()), before)

    def test_changed_common_policy_reaches_five_devices_without_freezing_old_values_locally(self):
        remote = self.shared / ".syncmysaves/config.yaml"
        remote.parent.mkdir()
        remote.write_text("config_sync: {enabled: true}\nlogging:\n"
                          "  retention_days: 45 # my log policy\n"
                          "backup: {retention_days: 60}\ngames: {}\n")
        os.utime(remote, (2000, 2000))
        for index, platform in enumerate(("windows", "windows", "linux", "steamos", "linux")):
            with self.subTest(device=index, platform=platform):
                directory = self.root / str(index)
                directory.mkdir()
                common = directory / "config.yaml"
                common.write_text("config_sync: {enabled: true}\nlogging: {retention_days: 14}\n"
                                  "backup: {retention_days: 30}\ngames: {}\n")
                os.utime(common, (1000, 1000))
                device = common.with_name("device.yaml")
                device.write_text(f"runtime: {{platform: {platform}}}\nstorage: {{mode: local}}\n"
                                  f"paths: {{local_sync_root: '{self.shared}'}}\ngames: {{}}\n"
                                  "logging: {directory: my-logs}\nbackup: {directory: my-backups}\n")
                before = device.read_bytes()
                config = pin_legacy_device_settings(load_config(common))
                config, direction = exchange_catalogue(config, None, Mock())
                self.assertEqual(direction, "download")
                self.assertEqual(config.section("logging"), {"directory": "my-logs", "retention_days": 45})
                self.assertEqual(config.section("backup"), {"directory": "my-backups", "retention_days": 60})
                self.assertEqual(device.read_bytes(), before)
                self.assertIn("# my log policy", common.read_text())

    def test_existing_different_local_policies_remain_explicit_overrides(self):
        self.common.write_text("logging: {retention_days: 14, level: INFO}\n"
                               "backup: {retention_days: 30}\ngames: {}\n")
        self.write_device(extra="logging: {retention_days: 90, level: INFO, directory: my-logs}\n"
                          "backup: {retention_days: 60, directory: my-backups}\n")
        config = pin_legacy_device_settings(load_config(self.common))
        self.assertEqual(config.common_raw["logging"]["retention_days"], 14)
        self.assertEqual(config.device_raw["logging"], {"retention_days": 90, "directory": "my-logs"})
        self.assertEqual(config.section("backup")["retention_days"], 60)

    def test_download_retains_shared_logging_but_does_not_import_another_devices_directory(self):
        self.common.write_text("config_sync: {enabled: true}\ngames: {}\n")
        self.write_device(extra="logging: {directory: my-logs}\nbackup: {directory: my-backups}\n")
        remote = self.shared / ".syncmysaves/config.yaml"
        remote.parent.mkdir()
        remote.write_text("config_sync: {enabled: true}\n"
                          "logging: {directory: other-logs, retention_days: 45}\n"
                          "backup: {directory: other-backups, retention_days: 60}\ngames: {}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(remote, (2000, 2000))
        config, _ = exchange_catalogue(load_config(self.common), None, Mock())
        self.assertEqual(read_yaml(self.common)["logging"], {"retention_days": 45})
        self.assertEqual(config.section("logging")["directory"], "my-logs")
        self.assertEqual(config.section("backup")["directory"], "my-backups")
        self.assertEqual(self.common.stat().st_mtime, 2000)

    def test_run_applies_downloaded_logging_policy_immediately_in_local_directory(self):
        self.common.write_text("config_sync: {enabled: true}\nlogging: {retention_days: 14}\ngames: {}\n")
        self.write_device(extra=f"logging: {{directory: '{self.root / 'my-logs'}'}}\n")
        remote = self.shared / ".syncmysaves/config.yaml"
        remote.parent.mkdir()
        remote.write_text("config_sync: {enabled: true}\n"
                          "logging: {level: DEBUG, retention_days: 45, max_bytes: 2048, backup_count: 7}\ngames: {}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(remote, (2000, 2000))
        with patch("sys.argv", ["run", "--config", str(self.common), "--config-sync-only"]), \
                patch("sync_my_saves.setup_logging", return_value=Mock()) as setup, patch("builtins.print"):
            self.assertEqual(main(), 0)
        self.assertEqual(setup.call_count, 2)
        self.assertEqual(setup.call_args.args, (self.root / "my-logs", "DEBUG", 2048, 7, 45))

    def test_first_download_preserves_migrated_choices_and_newer_server_games(self):
        for remote_policy in ("", "logging: {retention_days: 14}\n"):
            with self.subTest(remote_policy=remote_policy):
                self.common.write_text("config_sync: {enabled: true}\ngames: {}\n")
                self.write_device(extra="logging:\n  directory: my-logs\n"
                                  "  retention_days: 90 # my retention\n")
                remote = self.shared / ".syncmysaves/config.yaml"
                remote.parent.mkdir(exist_ok=True)
                remote.write_text("config_sync: {enabled: true}\ngames: {new: {name: New Game}}\n" + remote_policy)
                os.utime(self.common, (1000, 1000))
                os.utime(remote, (2000, 2000))
                config = pin_legacy_device_settings(load_config(self.common))
                config, direction = exchange_catalogue(config, None, Mock())
                self.assertEqual(direction, "download")
                self.assertIn("new", config.common_raw["games"])
                self.assertEqual(config.section("logging")["retention_days"], 90)
                self.assertEqual(self.common.stat().st_mtime, 2000)
                if remote_policy:
                    self.assertEqual(config.common_raw["logging"]["retention_days"], 14)
                    self.assertIn("# my retention", self.device.read_text())
                else:
                    self.assertEqual(config.common_raw["logging"]["retention_days"], 90)
                    self.assertIn("# my retention", self.common.read_text())

    def test_failed_exchange_and_retry_keep_local_retention_and_history(self):
        self.common.write_text("config_sync: {enabled: true}\ngames: {}\n")
        self.write_device(extra="logging: {retention_days: 90}\nbackup: {retention_days: 60}\n")
        history = self.root / "history"
        history.mkdir()
        stamp = (datetime.now() - timedelta(days=45)).strftime("%Y%m%d_%H%M%S_%f")
        retained = history / f"device_{stamp}.yaml"
        retained.write_text("old device configuration\n")
        remote = self.shared / ".syncmysaves/config.yaml"
        remote.parent.mkdir()
        remote.write_text("config_sync: {enabled: true}\nlogging: {retention_days: 14}\n"
                          "backup: {retention_days: 7}\npaths: {local_sync_root: another-device}\n"
                          "games: {new: {name: New Game}}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(remote, (2000, 2000))
        config = pin_legacy_device_settings(load_config(self.common))
        with patch("core.config_sync.sync_common_config", side_effect=TransportError("offline")):
            with self.assertRaises(TransportError):
                exchange_catalogue(config, None, Mock())
        self.assertEqual(read_yaml(self.device)["backup"]["retention_days"], 60)
        config = pin_legacy_device_settings(load_config(self.common))
        config, direction = exchange_catalogue(config, None, Mock())
        self.assertEqual(direction, "download")
        self.assertIn("new", config.common_raw["games"])
        self.assertEqual(config.common_raw["backup"]["retention_days"], 7)
        self.assertEqual(config.section("backup")["retention_days"], 60)
        self.assertEqual(config.section("logging")["retention_days"], 90)
        self.assertTrue(retained.exists())


if __name__ == "__main__":
    unittest.main()
