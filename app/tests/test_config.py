from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # noqa: F401
except ModuleNotFoundError:
    yaml = None

from core.game_id import make_game_id

if yaml is not None:
    from core.config import load_config
    from core.errors import ConfigError
    from core.transport_factory import create_game_transports


@unittest.skipIf(yaml is None, "PyYAML не установлен в системном Python")
class ConfigTests(unittest.TestCase):
    def test_scan_options_are_optional_local_overrides_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text("paths: {sftp_sync_root: /saves}\ngames: {game: {windows: unused}}\n", encoding="utf-8")
            device = root / "device.yaml"
            for options, expected in (("", 1), ("scan_channels: 1", 1), ("scan_channels: 2", 2),
                                      ("scan_channels: 4, scan_timeout_seconds: 15", 4), ("scan_channels: 8", 8)):
                device.write_text("runtime: {platform: windows}\nstorage: {mode: sftp}\nsftp: {" + options + "}\n")
                with self.subTest(options=options):
                    config = load_config(root / "config.yaml")
                    _, remote = create_game_transports(config, config.games[0], object())
                    self.assertEqual(remote.scan_channels, expected)
                    self.assertNotIn("scan_channels", config.common_raw.get("sftp", {}))
            for options in ("scan_channels: 0", "scan_channels: -1", "scan_channels: 3", "scan_channels: 16",
                            "scan_channels: '8'", "scan_channels: true", "scan_channels: 2.0",
                            "scan_timeout_seconds: 0", "scan_timeout_seconds: .inf", "scan_timeout_seconds: .nan"):
                device.write_text("runtime: {platform: windows}\nstorage: {mode: sftp}\nsftp: {" + options + "}\n")
                with self.subTest(options=options), self.assertRaises(ConfigError):
                    load_config(root / "config.yaml")

    def test_device_config_overrides_role_and_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text(
                "paths:\n  sftp_sync_root: /saves\n"
                "games:\n  game:\n    windows: 'C:\\\\Saves'\n    steamos: /deck/saves\n",
                encoding="utf-8",
            )
            (root / "device.yaml").write_text(
                "runtime:\n  platform: windows\nstorage:\n  mode: sftp\n"
                "sftp:\n  host: localhost\n",
                encoding="utf-8",
            )
            config = load_config(root / "config.yaml")
            self.assertEqual(config.platform, "windows")
            self.assertEqual(config.storage_mode, "sftp")

    def test_path_for_other_platform_may_be_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text(
                "paths:\n  local_sync_root: 'C:\\\\Shared'\n"
                "games:\n  game:\n    windows: 'C:\\\\Saves'\n    steamos: ''\n",
                encoding="utf-8",
            )
            (root / "device.yaml").write_text(
                "runtime:\n  platform: windows\nstorage:\n  mode: local\n",
                encoding="utf-8",
            )
            config = load_config(root / "config.yaml")
            self.assertEqual(config.games[0].local_path, 'C:\\\\Saves')



class GameIdTests(unittest.TestCase):
    def test_game_id_uses_transliterated_consonants_and_digits(self):
        self.assertEqual(make_game_id("Cyberpunk 2077"), "cybrpnk2077")
        self.assertEqual(make_game_id("Ведьмак 3"), "vdmk3")


if __name__ == "__main__":
    unittest.main()
