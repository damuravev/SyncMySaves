from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

from add_game import main, ensure_filter_template, detect_platform
from core.config_sync import sync_common_config
from core.local_transport import LocalTransport
from core.yaml_edit import read_yaml, save_config


class YamlEditingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "config.yaml"
        self.original = """# Мои подключения
sftp:
  # host: test.example.org  # временный сервер
  host: 'main.example.org' # рабочий сервер
runtime:
  platform: windows
games:
  old:
    name: "Моя игра" # оставить название
    windows: '' # заполнить позже
    steamos: '/deck/saves'
    filters:
      include:
        files: [] # пользовательский выбор
        glob: ['*.sav']
# конец моего конфига
"""
        self.config.write_text(self.original, encoding="utf-8")

    def run_wizard(self, *arguments, answers=None):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output), patch("sys.argv", ["add_game", "--config", str(self.config), *arguments]), \
                patch("builtins.input", side_effect=AssertionError("Unexpected prompt") if answers is None else answers):
            result = main()
        return result, output.getvalue()

    def write_catalog(self):
        self.config.write_text("""games:
  shared:
    name: Shared Game
    enabled: true
    path_templates:
      windows: ['C:/Shared/Saves', 'D:/Shared/Saves']
      linux: ['/home/player/shared']
      steamos: ['/home/deck/shared']
      macos: ['/Users/player/Shared']
""", encoding="utf-8")

    def write_device(self, platform="windows", games="{}", path=None):
        path = path or self.config.with_name("device.yaml")
        path.write_text(f"# Это устройство\nruntime:\n  platform: {platform}\ngames: {games}\n", encoding="utf-8")
        return path

    def test_add_and_update_preserve_user_comments_and_quotes(self):
        output = io.StringIO()
        with redirect_stdout(output), patch("sys.argv", ["add_game", "--config", str(self.config), "--name", "New Game",
                                "--windows", "C:\\Saves", "--steamos", ""]):
            self.assertEqual(main(), 0)
        with redirect_stdout(output), patch("sys.argv", ["add_game", "--config", str(self.config), "--game-id", "old",
                                "--windows", "C:\\Old"]):
            self.assertEqual(main(), 0)
        self.assertIn("Игра добавлена: New Game", output.getvalue())
        self.assertIn("Игра обновлена: Моя игра", output.getvalue())
        text = self.config.read_text(encoding="utf-8")
        for comment in ("# Мои подключения", "# host: test.example.org  # временный сервер",
                        "# рабочий сервер", "# оставить название", "# заполнить позже",
                        "# пользовательский выбор", "# конец моего конфига"):
            self.assertIn(comment, text)
        self.assertIn("host: 'main.example.org'", text)
        self.assertIn('name: "Моя игра"', text)
        self.assertEqual(text.count("# SaveSync: памятка по фильтрам"), 1)
        data = read_yaml(self.config)
        self.assertEqual(data["games"]["old"]["windows"], "")
        self.assertEqual(data["games"]["old"]["path_templates"]["windows"], ["C:\\Old"])
        device = read_yaml(self.config.with_name("device.yaml"))
        self.assertEqual(device["games"]["old"]["path"], "C:\\Old")
        self.assertEqual(data["games"]["old"]["filters"]["include"]["glob"], ["*.sav"])
        histories = list((self.root / "history").glob("config_*.yaml"))
        self.assertEqual(len(histories), 2)
        self.assertIn(self.original, [p.read_text(encoding="utf-8") for p in histories])

    def test_five_devices_on_same_platform_keep_independent_paths(self):
        self.write_catalog()
        devices = [self.write_device(path=self.root / f"device-{index}.yaml") for index in range(5)]
        for index, device in enumerate(devices):
            result, _ = self.run_wizard("--device-config", str(device), "--game-id", "shared",
                                        "--path", f"D:/Computer-{index}/Saves")
            self.assertEqual(result, 0)
        for index, device in enumerate(devices):
            local = read_yaml(device)["games"]["shared"]
            self.assertEqual(local, {"path": f"D:/Computer-{index}/Saves", "enabled": True})
        catalog = read_yaml(self.config)["games"]["shared"]
        self.assertTrue(catalog["enabled"])
        self.assertEqual(len(catalog["path_templates"]["windows"]), 7)
        self.assertNotIn("path", catalog)

    def test_disable_is_local_and_does_not_modify_common_catalog(self):
        self.write_catalog()
        first = self.write_device(games="{shared: {path: 'C:/First', enabled: true}}")
        second = self.write_device(games="{shared: {path: 'D:/Second', enabled: true}}", path=self.root / "second.yaml")
        common = self.config.read_text(encoding="utf-8")
        other = second.read_text(encoding="utf-8")
        result, output = self.run_wizard("--game-id", "shared", "--disable")
        self.assertEqual(result, 0)
        self.assertIn("отключена на этом устройстве", output)
        self.assertFalse(read_yaml(first)["games"]["shared"]["enabled"])
        self.assertEqual(self.config.read_text(encoding="utf-8"), common)
        self.assertEqual(second.read_text(encoding="utf-8"), other)

    def test_shared_hint_selected_with_enter_only_suggests_current_platform(self):
        self.write_catalog()
        device = self.write_device(platform="linux")
        result, output = self.run_wizard(answers=["1", ""])
        self.assertEqual(result, 0)
        self.assertEqual(read_yaml(device)["games"]["shared"]["path"], "/home/player/shared")
        self.assertIn("/home/player/shared", output)
        for other in ("C:/Shared", "/home/deck/shared", "/Users/player/Shared"):
            self.assertNotIn(other, output)

    def test_connected_games_can_change_path_and_select_another_hint(self):
        self.write_catalog()
        device = self.write_device(games="{shared: {path: 'C:/Current', enabled: true}}")
        result, output = self.run_wizard(answers=["1", "2"])
        self.assertEqual(result, 0)
        self.assertIn("подключена; можно изменить путь", output)
        self.assertEqual(read_yaml(device)["games"]["shared"]["path"], "D:/Shared/Saves")

    def test_new_game_prompts_for_only_local_path(self):
        self.write_catalog()
        device = self.write_device(platform="macos")
        result, _ = self.run_wizard(answers=["0", "New macOS Game", "/Users/user/Saves"])
        self.assertEqual(result, 0)
        game_id = next(key for key in read_yaml(device)["games"] if key != "shared")
        catalog = read_yaml(self.config)["games"][game_id]
        self.assertEqual(catalog["path_templates"], {"macos": ["/Users/user/Saves"]})

    def test_private_path_never_enters_shared_catalog(self):
        self.write_catalog()
        device = self.write_device()
        result, _ = self.run_wizard("--game-id", "shared", "--path", "C:/Private-User/Saves", "--private-path")
        self.assertEqual(result, 0)
        self.assertEqual(read_yaml(device)["games"]["shared"]["path"], "C:/Private-User/Saves")
        self.assertNotIn("Private-User", self.config.read_text(encoding="utf-8"))

    def test_private_path_also_protects_current_os_flag_used_as_local_path(self):
        self.write_catalog()
        device = self.write_device()
        result, _ = self.run_wizard("--game-id", "shared", "--windows", "C:/Private-User/Saves", "--private-path")
        self.assertEqual(result, 0)
        self.assertEqual(read_yaml(device)["games"]["shared"]["path"], "C:/Private-User/Saves")
        self.assertNotIn("Private-User", self.config.read_text(encoding="utf-8"))

    def test_os_flags_add_shared_hints_and_only_current_os_is_connected(self):
        self.write_catalog()
        device = self.write_device(platform="linux")
        result, _ = self.run_wizard("--game-id", "shared", "--linux", "/mnt/local-saves",
                                    "--macos", "/Users/another/Saves", "--windows", "E:/Saves")
        self.assertEqual(result, 0)
        local = read_yaml(device)["games"]["shared"]
        self.assertEqual(local, {"path": "/mnt/local-saves", "enabled": True})
        templates = read_yaml(self.config)["games"]["shared"]["path_templates"]
        self.assertIn("/mnt/local-saves", templates["linux"])
        self.assertIn("/Users/another/Saves", templates["macos"])
        self.assertIn("E:/Saves", templates["windows"])

    def test_all_supported_platforms_are_detected_from_local_device(self):
        for platform in ("windows", "linux", "steamos", "macos"):
            with self.subTest(platform=platform):
                self.write_device(platform=platform)
                self.assertEqual(detect_platform(read_yaml(self.config), self.config, None), platform)

    def test_legacy_migration_preserves_other_games_before_first_local_change(self):
        data = read_yaml(self.config)
        data["games"]["old"]["windows"] = "C:/Old"
        data["games"]["other"] = {"name": "Other", "windows": "D:/Other", "enabled": True}
        data["games"]["missing"] = {"name": "Not installed", "steamos": "/deck/missing"}
        save_config(self.config, data)
        device = self.config.with_name("device.yaml")
        device.write_text("# Сохранить комментарий\nruntime:\n  platform: windows\n", encoding="utf-8")
        result, _ = self.run_wizard("--game-id", "old", "--path", "C:/Changed")
        self.assertEqual(result, 0)
        local = read_yaml(device)["games"]
        self.assertEqual(local["old"]["path"], "C:/Changed")
        self.assertEqual(local["other"], {"path": "D:/Other", "enabled": True})
        self.assertNotIn("missing", local)
        self.assertIn("# Сохранить комментарий", device.read_text(encoding="utf-8"))

    def test_explicit_empty_local_games_does_not_migrate_legacy_common_paths(self):
        device = self.write_device()
        result, _ = self.run_wizard("--name", "New Game", "--path", "C:/New")
        self.assertEqual(result, 0)
        self.assertNotIn("old", read_yaml(device)["games"])

    def test_missing_device_can_be_created_from_legacy_platform(self):
        result, _ = self.run_wizard("--game-id", "old", "--path", "C:/Local")
        self.assertEqual(result, 0)
        device = read_yaml(self.config.with_name("device.yaml"))
        self.assertEqual(device["runtime"]["platform"], "windows")
        self.assertEqual(device["games"]["old"]["path"], "C:/Local")

    def test_missing_platform_does_not_modify_either_config(self):
        self.write_catalog()
        original = self.config.read_text(encoding="utf-8")
        result, output = self.run_wizard("--game-id", "shared", "--path", "/saves")
        self.assertEqual(result, 1)
        self.assertIn("runtime.platform", output)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertFalse(self.config.with_name("device.yaml").exists())

    def test_device_history_and_comments_are_preserved(self):
        self.write_catalog()
        device = self.write_device(games="{shared: {path: 'C:/Old', enabled: true}}")
        original = device.read_text(encoding="utf-8")
        result, _ = self.run_wizard("--game-id", "shared", "--path", "C:/New", "--private-path")
        self.assertEqual(result, 0)
        text = device.read_text(encoding="utf-8")
        self.assertIn("# Это устройство", text)
        self.assertNotIn("# SaveSync: памятка по фильтрам", text)
        self.assertEqual([path.read_text(encoding="utf-8") for path in (self.root / "history").glob("device_*.yaml")], [original])

    def test_generated_hints_move_to_header_without_repetition(self):
        self.config.write_text(self.original.replace("      include:",
            "      # include пустой — синхронизируются все файлы; exclude пустой — ничего не исключается.\n      include:"), encoding="utf-8")
        data = read_yaml(self.config)
        ensure_filter_template(data["games"]["old"])
        save_config(self.config, data)
        first = self.config.read_text(encoding="utf-8")
        save_config(self.config, read_yaml(self.config))
        self.assertEqual(self.config.read_text(encoding="utf-8"), first)
        self.assertNotIn("# include пустой — синхронизируются", first)
        self.assertEqual(len(list((self.root / "history").iterdir())), 1)

    def test_hint_text_inside_scalar_is_not_removed(self):
        self.config.write_text(self.original + "notes: |\n  # Маски, например: '*.sav' или '**/*.tmp'\n", encoding="utf-8")
        data = read_yaml(self.config)
        original_notes = data["notes"]
        save_config(self.config, data)
        self.assertEqual(read_yaml(self.config)["notes"], original_notes)

    def test_download_history_survives_multiple_backup_rotations(self):
        import os
        from unittest.mock import Mock
        remote = self.root / "remote"
        remote.mkdir()
        os.utime(self.config, (1000, 1000))
        for index in (1, 2):
            target = remote / "config.yaml"
            target.write_text(f"# remote {index}\ngames: {{}}\n", encoding="utf-8")
            os.utime(target, (1000 + index * 100, 1000 + index * 100))
            self.assertEqual(sync_common_config(self.config, LocalTransport(remote), "config.yaml", 1, False, Mock()), "download")
        history = [p.read_text(encoding="utf-8") for p in (self.root / "history").iterdir()]
        self.assertIn(self.original, history)
        self.assertIn("# remote 1\ngames: {}\n", history)
        self.assertFalse(self.config.with_suffix(".yaml.savesync.bak").exists())
