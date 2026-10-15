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
        self.assertNotIn("sftp", read_yaml(self.common))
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
        shared_config = self.shared / ".savesync/config.yaml"
        shared_config.parent.mkdir()
        shared_config.write_text("paths: {sftp_sync_root: Saves}\nsftp: {host: other-device}\n"
                                 "config_sync: {enabled: true}\ngames: {game: {name: Existing Game}}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(shared_config, (2000, 2000))
        device_bytes = self.device.read_bytes()
        config, direction = exchange_catalogue(load_config(self.common), None, Mock())
        self.assertEqual(direction, "download")
        self.assertNotIn("paths", read_yaml(self.common))
        self.assertNotIn("sftp", read_yaml(self.common))
        self.assertEqual(config.section("paths")["sftp_sync_root"], "/root/Saves")
        self.assertEqual(self.device.read_bytes(), device_bytes)
        self.assertEqual(self.common.stat().st_mtime, 2000)
        config, direction = exchange_catalogue(config, None, Mock())
        self.assertEqual(direction, "upload")
        self.assertNotIn("paths", read_yaml(shared_config))
        self.assertEqual(read_yaml(shared_config)["games"]["game"]["name"], "Existing Game")

    def test_cleanup_does_not_overwrite_a_newer_server_game_catalogue(self):
        self.common.write_text("paths: {sftp_sync_root: Saves}\nconfig_sync: {enabled: true}\n"
                               "games: {old: {name: Old Game}}\n")
        self.device.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                               f"paths: {{local_sync_root: '{self.shared}'}}\ngames: {{}}\n")
        shared_config = self.shared / ".savesync/config.yaml"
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
        shared_config = self.shared / ".savesync/config.yaml"
        shared_config.parent.mkdir()
        shared_config.write_text("paths: {sftp_sync_root: Saves}\nconfig_sync: {enabled: true}\ngames: {}\n")
        os.utime(self.common, (1000, 1000))
        os.utime(shared_config, (2000, 2000))
        before = self.common.read_bytes(), self.device.read_bytes(), shared_config.read_bytes()
        exchange_catalogue(load_config(self.common), None, Mock(), dry_run=True)
        self.assertEqual((self.common.read_bytes(), self.device.read_bytes(), shared_config.read_bytes()), before)


if __name__ == "__main__":
    unittest.main()
