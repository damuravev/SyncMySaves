from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from core.config import load_config, pin_legacy_device_settings
from core.config_sync import exchange_catalogue
from core.local_transport import LocalTransport
from core.yaml_edit import read_yaml


class ConfigSeparationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.common = self.root / "config.yaml"
        self.device = self.root / "device.yaml"
        self.shared = self.root / "shared"
        self.shared.mkdir()

    def test_legacy_duplicate_is_removed_without_replacing_local_root_or_catalogue_age(self):
        original = ("# Shared games\npaths: {sftp_sync_root: Saves}\n"
                    "sftp: {host: old-server, username: old-user}\n"
                    "games: {game: {name: My Game}}\n")
        self.common.write_text(original)
        self.device.write_text("runtime: {platform: windows}\nstorage: {mode: sftp}\n"
                               "paths: {sftp_sync_root: /root/Saves}\n"
                               "sftp: {host: server, username: user, auth: {type: password, password: private}}\n"
                               "games: {}\n")
        device_bytes = self.device.read_bytes()
        os.utime(self.common, (1000, 1000))
        config = pin_legacy_device_settings(load_config(self.common))
        self.assertEqual(self.device.read_bytes(), device_bytes)
        self.assertEqual(config.section("paths")["sftp_sync_root"], "/root/Saves")
        self.assertNotIn("paths", read_yaml(self.common))
        self.assertEqual(read_yaml(self.common)["sftp"], {"host": "old-server", "username": "old-user"})
        self.assertEqual(self.common.stat().st_mtime, 1000)
        history = list((self.root / "history").glob("config_*.yaml"))
        self.assertEqual([path.read_text() for path in history], [original])

    def test_old_single_config_settings_are_saved_locally_before_removal(self):
        self.common.write_text("runtime: {platform: windows}\nstorage: {mode: sftp}\n"
                               "paths: {sftp_sync_root: Saves}\n"
                               "sftp: {host: server, auth: {type: key, key_file: private-key}}\n"
                               "games: {game: {windows: 'C:/Saves'}}\n")
        self.device.write_text("# Device settings\nruntime: {platform: windows}\n")
        config = pin_legacy_device_settings(load_config(self.common))
        self.assertEqual(config.section("paths")["sftp_sync_root"], "Saves")
        self.assertEqual(config.device_raw["sftp"]["auth"]["key_file"], "private-key")
        self.assertEqual(config.games[0].local_path, "C:/Saves")
        self.assertNotIn("private-key", self.common.read_text())
        self.assertNotIn("paths", config.common_raw)

    def test_downloaded_legacy_catalogue_cannot_bring_another_device_root_back(self):
        self.common.write_text("config_sync: {enabled: true}\ngames: {}\n")
        self.device.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                               f"paths: {{local_sync_root: '{self.shared}', sftp_sync_root: /root/Saves}}\n"
                               "games: {}\n")
        shared_config = self.shared / ".syncmysaves/config.yaml"
        shared_config.parent.mkdir()
        shared_config.write_text("paths: {sftp_sync_root: Saves}\nsftp: {host: other-device}\n"
                                 "config_sync: {enabled: true}\ngames: {game: {name: Existing Game}}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(shared_config, (2000, 2000))
        device_bytes = self.device.read_bytes()
        config, direction = exchange_catalogue(load_config(self.common), None, Mock())
        self.assertEqual(direction, "download")
        self.assertNotIn("paths", read_yaml(self.common))
        self.assertEqual(read_yaml(self.common)["sftp"]["host"], "other-device")
        self.assertEqual(config.section("paths")["sftp_sync_root"], "/root/Saves")
        self.assertEqual(self.device.read_bytes(), device_bytes)
        self.assertEqual(self.common.stat().st_mtime, 2000)
        config, direction = exchange_catalogue(config, None, Mock())
        self.assertEqual(direction, "upload")
        self.assertNotIn("paths", read_yaml(shared_config))
        self.assertEqual(read_yaml(shared_config)["games"]["game"]["name"], "Existing Game")

    def test_shared_connection_and_comments_reach_five_devices_without_local_overrides(self):
        original = ("# My shared connection\nsftp:\n"
                    "  # host: backup.example  # spare address\n"
                    "  host: 'main.example' # preferred server\n"
                    "  port: 2222 # SSH port\n  username: player # server account\n"
                    "  retries: 4 # slow connection\n"
                    "config_sync: {enabled: true}\ngames: {}\n")
        self.common.write_text(original)
        self.device.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                               f"paths: {{local_sync_root: '{self.shared}'}}\n"
                               "sftp: {auth: {type: password, password: private}}\ngames: {}\n")
        config = pin_legacy_device_settings(load_config(self.common))
        self.assertEqual(self.common.read_text(), original)
        exchange_catalogue(config, None, Mock())
        for index in range(5):
            directory = self.root / f"device-{index}"
            directory.mkdir()
            common = directory / "config.yaml"
            common.write_text("config_sync: {enabled: true}\ngames: {}\n")
            os.utime(common, (0, 0))
            device = directory / "device.yaml"
            device.write_bytes(self.device.read_bytes())
            before = device.read_bytes()
            config = pin_legacy_device_settings(load_config(common))
            config, direction = exchange_catalogue(config, None, Mock())
            self.assertEqual(direction, "download")
            self.assertEqual(common.read_text(), original)
            self.assertEqual(config.section("sftp")["host"], "main.example")
            self.assertEqual(config.section("sftp")["port"], 2222)
            self.assertEqual(config.section("sftp")["username"], "player")
            self.assertEqual(device.read_bytes(), before)
            self.assertNotIn("private", common.read_text())

    def test_local_connection_is_restored_to_common_with_comments_and_history(self):
        self.common.write_text("config_sync: {enabled: true}\ngames: {}\n")
        self.device.write_text("runtime: {platform: linux}\nstorage: {mode: sftp}\n"
                               "paths: {sftp_sync_root: /saves}\nsftp:\n"
                               "  # host: backup.example # spare server\n"
                               "  host: 'main.example' # preferred server\n"
                               "  port: 2222 # SSH port\n  username: player\n"
                               "  scan_channels: 4\n  auth: {password: private}\ngames: {}\n")
        original_device = self.device.read_text()
        os.utime(self.common, (1000, 1000))
        config = pin_legacy_device_settings(load_config(self.common))
        self.assertEqual(config.common_raw["sftp"], {"host": "main.example", "port": 2222, "username": "player"})
        from core.credentials import restore_secrets
        self.assertEqual(restore_secrets(config.device_raw, self.root)["sftp"],
                         {"scan_channels": 4, "auth": {"password": "private"}})
        for comment in ("# host: backup.example # spare server", "# preferred server", "# SSH port"):
            self.assertIn(comment, self.common.read_text())
        self.assertEqual(self.common.stat().st_mtime, 1000)
        # History retains the old settings and comments, with encrypted secrets.
        from core.yaml_edit import editor
        self.assertIn(editor().load(original_device),
                      [restore_secrets(editor().load(p.read_text()), self.root)
                       for p in (self.root / "history").glob("device_*.yaml")])
        before = self.common.read_bytes(), self.device.read_bytes()
        pin_legacy_device_settings(config)
        self.assertEqual((self.common.read_bytes(), self.device.read_bytes()), before)

    def test_comments_removed_by_previous_migration_are_recovered_from_matching_history(self):
        self.common.write_text("games: {}\n")
        self.device.write_text("runtime: {platform: linux}\nstorage: {mode: sftp}\n"
                               "paths: {sftp_sync_root: /saves}\n"
                               "sftp: {host: main.example, port: 2222, username: player, auth: {password: private}}\n"
                               "games: {}\n")
        history = self.root / "history"
        history.mkdir()
        (history / "config_20261015_120000_000000.yaml").write_text(
            "sftp:\n  # host: alternate.example # spare\n"
            "  host: 'main.example' # my server\n  port: 2222 # my port\n"
            "  username: player\n  auth: {password: old-secret}\ngames: {}\n")
        pin_legacy_device_settings(load_config(self.common))
        self.assertIn("# host: alternate.example # spare", self.common.read_text())
        self.assertIn("# my server", self.common.read_text())
        self.assertIn("# my port", self.common.read_text())
        self.assertNotIn("secret", self.common.read_text())
        self.assertNotIn("private", self.common.read_text())

    def test_downloaded_endpoint_change_stops_before_using_the_old_sftp_connection(self):
        self.common.write_text("sftp: {host: old.example, username: player}\n"
                               "config_sync: {enabled: true}\ngames: {}\n")
        self.device.write_text("runtime: {platform: linux}\nstorage: {mode: sftp}\n"
                               "paths: {sftp_sync_root: /saves}\ngames: {}\n")
        remote = self.shared / "config.yaml"
        remote.write_text("sftp: {host: new.example, username: player}\n"
                          "config_sync: {enabled: true}\ngames: {}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(remote, (2000, 2000))
        from unittest.mock import patch
        from core.errors import SyncMySavesError
        with patch("core.config_sync.create_shared_transport", return_value=LocalTransport(self.shared)), \
                patch("core.brand_migration.create_shared_transport", return_value=LocalTransport(self.shared)):
            with self.assertRaisesRegex(SyncMySavesError, "Повторите запуск"):
                exchange_catalogue(load_config(self.common), Mock(), Mock())
        self.assertEqual(load_config(self.common).section("sftp")["host"], "new.example")

    def test_cleanup_does_not_overwrite_a_newer_server_game_catalogue(self):
        self.common.write_text("paths: {sftp_sync_root: Saves}\nconfig_sync: {enabled: true}\n"
                               "games: {old: {name: Old Game}}\n")
        self.device.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                               f"paths: {{local_sync_root: '{self.shared}'}}\ngames: {{}}\n")
        shared_config = self.shared / ".syncmysaves/config.yaml"
        shared_config.parent.mkdir()
        shared_config.write_text("config_sync: {enabled: true}\ngames: {new: {name: New Game}}\n")
        remote_bytes = shared_config.read_bytes()
        os.utime(self.common, (1000, 1000))
        os.utime(shared_config, (2000, 2000))
        config = pin_legacy_device_settings(load_config(self.common))
        config, direction = exchange_catalogue(config, None, Mock())
        self.assertEqual(direction, "download")
        self.assertEqual(set(config.common_raw["games"]), {"new"})
        self.assertEqual(shared_config.read_bytes(), remote_bytes)

    def test_dry_run_never_cleans_or_rewrites_either_config(self):
        self.common.write_text("config_sync: {enabled: true}\ngames: {}\n")
        self.device.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                               f"paths: {{local_sync_root: '{self.shared}'}}\ngames: {{}}\n")
        shared_config = self.shared / ".syncmysaves/config.yaml"
        shared_config.parent.mkdir()
        shared_config.write_text("paths: {sftp_sync_root: Saves}\nconfig_sync: {enabled: true}\ngames: {}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(shared_config, (2000, 2000))
        before = self.common.read_bytes(), self.device.read_bytes(), shared_config.read_bytes()
        exchange_catalogue(load_config(self.common), None, Mock(), dry_run=True)
        self.assertEqual((self.common.read_bytes(), self.device.read_bytes(), shared_config.read_bytes()), before)


if __name__ == "__main__":
    unittest.main()
