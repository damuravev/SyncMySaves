from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

from add_game import main, ensure_filter_template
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
        self.assertEqual(data["games"]["old"]["windows"], "C:\\Old")
        self.assertEqual(data["games"]["old"]["filters"]["include"]["glob"], ["*.sav"])
        histories = list((self.root / "history").iterdir())
        self.assertEqual(len(histories), 2)
        self.assertIn(self.original, [p.read_text(encoding="utf-8") for p in histories])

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
