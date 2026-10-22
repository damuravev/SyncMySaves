from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from core.brand_migration import RECEIPT
from core.config import load_config
from core.layout import ROOT
from core.yaml_edit import read_yaml
from migrate_server_config import MigrationError, convert, migrate
from sync_my_saves import main


class ServerConfigMigrationTests(unittest.TestCase):
    def test_server_helper_runs_with_only_documented_files_and_no_dependencies(self):
        with tempfile.TemporaryDirectory(prefix="tools игры ") as temp:
            app = Path(temp) / "app"
            (app / "core").mkdir(parents=True)
            for relative in ("migrate_server_config.py", "core/cli.py", "core/__init__.py"):
                shutil.copy2(ROOT / "app" / relative, app / relative)
            config = Path(temp) / "config.yaml"
            config.write_text("config_sync:\n  enabled: true\n  directory: .savesync\n")
            result = subprocess.run([sys.executable, "-S", str(app / "migrate_server_config.py"), "--config", str(config)],
                                    capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("directory: .syncmysaves", config.read_text())
    def test_conversion_changes_only_two_block_scalars_and_preserves_game_ids(self):
        text = ("# SaveSync user comment\nconfig_sync:\n  enabled: true\n"
                "  directory: '.savesync' # keep this\n  filename: config.yaml\n"
                'sync:\n  temp_suffix: ".savesync.tmp"\n'
                "games:\n  savesync: {name: SaveSync, path_templates: {linux: ['/games/savesync']}}\n")
        expected = text.replace("directory: '.savesync'", "directory: '.syncmysaves'").replace(
            'temp_suffix: ".savesync.tmp"', 'temp_suffix: ".syncmysaves.tmp"')
        self.assertEqual(convert(text), expected)
        self.assertEqual(convert(expected), expected)
        self.assertIn("  savesync:", expected)

    def test_ambiguous_or_custom_layout_is_rejected_before_any_write(self):
        for text in ("config_sync: {directory: .savesync}\n",
                     "config_sync:\n  directory: custom\n",
                     "config_sync:\n  directory: .savesync\n  directory: .savesync\n",
                     "games: {}\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "config.yaml"
                path.write_text(text)
                with self.assertRaises(MigrationError):
                    migrate(path)
                self.assertEqual(path.read_text(), text)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_backup_mtime_comments_and_idempotent_retry(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            path = Path(temp) / "config.yaml"
            shutil.copy2(ROOT / "app/templates/config.example.yaml", path)
            old = path.read_text(encoding="utf-8").replace(".syncmysaves", ".savesync")
            path.write_text(old, encoding="utf-8")
            os.utime(path, (1000, 1000))
            migrate(path)
            backup = path.with_name("config.yaml.savesync.bak")
            self.assertEqual(backup.read_text(encoding="utf-8"), old)

            self.assertEqual(path.stat().st_mtime, 1000)
            self.assertEqual(backup.stat().st_mtime, 1000)
            before = path.read_bytes(), backup.read_bytes()
            migrate(path)
            self.assertEqual((path.read_bytes(), backup.read_bytes()), before)
            path.write_text(old, encoding="utf-8")
            with self.assertRaises(FileExistsError):
                migrate(path)
            self.assertEqual(path.read_text(encoding="utf-8"), old)
            self.assertEqual(backup.read_text(encoding="utf-8"), old)

    def test_windows_line_endings_are_preserved_in_server_file_and_backup(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            path = Path(temp) / "config.yaml"
            old = b"# comment\r\nconfig_sync:\r\n  directory: '.savesync' # keep\r\nsync:\r\n  temp_suffix: .savesync.tmp\r\n"
            path.write_bytes(old)
            migrate(path)
            self.assertEqual(path.read_bytes(), old.replace(b".savesync", b".syncmysaves"))
            self.assertEqual(path.with_name("config.yaml.savesync.bak").read_bytes(), old)

    def test_document_has_all_ten_checkpoints_and_valid_bash_blocks(self):
        text = (ROOT / "docs/MIGRATION_SAVESYNC_TO_SYNCMYSAVES.md").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^## Этап \d+\.", text, re.M)), 10)
        self.assertEqual(text.count("**Как понять, что всё получилось:**"), 10)
        bash = shutil.which("bash")
        if bash:
            for block in re.findall(r"```bash\n(.*?)\n```", text, re.S):
                result = subprocess.run([bash, "-n"], input=block, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Server commands use GNU Linux tools")
    def test_documented_server_commands_backup_rename_verify_and_rollback(self):
        # Run the actual published shell blocks, replacing only the interactive
        # path selection with known temporary paths. Never touch a real server.
        text = (ROOT / "docs/MIGRATION_SAVESYNC_TO_SYNCMYSAVES.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```bash\n(.*?)\n```", text, re.S)
        backup = next(b for b in blocks if "Реальный полный путь" in b)
        rename = next(b for b in blocks if "mv -T" in b and "config-before.sha256" in b)
        verify = next(b for b in blocks if "games-after.metadata" in b)
        rollback = next(b for b in blocks if "ROLLBACK_NEW=" in b)
        with tempfile.TemporaryDirectory(prefix="migration VPS игры ") as temp:
            base = Path(temp)
            shared = base / "saves"
            (shared / ".savesync").mkdir(parents=True)
            (shared / ".savesync/config.yaml").write_text("config_sync:\n  enabled: true\n  directory: .savesync\nsync:\n  temp_suffix: .savesync.tmp\ngames:\n  bg3: {name: Игра}\n", encoding="utf-8")
            (shared / "bg3/Папка").mkdir(parents=True)
            saved = shared / "bg3/Папка/slot.sav"
            saved.write_bytes(b"independent-game-save")
            os.utime(saved, ns=(1_123_456_789, 2_987_654_321))
            original = saved.read_bytes(), saved.stat().st_mtime_ns
            backup = backup.replace("read -r -p 'Реальный полный путь к общему каталогу на VPS: ' SYNC_ROOT", "SYNC_ROOT=\"$TEST_SHARED\"")
            config_command = f'"{sys.executable}" "$TEST_EDITOR" --config "$SYNC_ROOT/.syncmysaves/config.yaml"'
            script = "\n".join([backup, rename, config_command, verify, rollback])
            env = {**os.environ, "HOME": str(base), "TEST_SHARED": str(shared),
                   "TEST_EDITOR": str(ROOT / "app/migrate_server_config.py")}
            result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((saved.read_bytes(), saved.stat().st_mtime_ns), original)
            self.assertTrue((shared / ".savesync/config.yaml").exists())
            self.assertFalse((shared / ".syncmysaves").exists())
            self.assertEqual(len(list(base.glob("saves.after-syncmysaves-*"))), 1)

    def test_fresh_devices_download_migrated_catalogue_without_old_state(self):
        from core.brand_migration import BARRIER, SERVER_MARKER, SERVER_VERSION
        for platform in ("windows", "linux", "steamos"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
                base = Path(temp)
                common = base / "config.yaml"
                shared = base / "shared"
                (shared / ".syncmysaves").mkdir(parents=True)
                (shared / ".savesync").write_bytes(BARRIER)
                (shared / SERVER_MARKER).write_bytes(SERVER_VERSION)
                remote = shared / ".syncmysaves/config.yaml"
                remote.write_text("config_sync: {enabled: true, directory: .syncmysaves}\ngames: {bg3: {name: Игра}}\n", encoding="utf-8")
                shutil.copy2(ROOT / "app/templates/config.example.yaml", common)
                os.utime(common, (0, 0))
                device = common.with_name("device.yaml")
                device.write_text(f"setup: {{configured: true}}\nruntime: {{platform: {platform}}}\n"
                                  f"storage: {{mode: local}}\npaths: {{local_sync_root: '{shared}'}}\ngames: {{}}\n", encoding="utf-8")
                before = remote.read_bytes()
                with patch("sys.argv", ["run", "--config", str(common), "--config-sync-only"]), \
                        patch("sync_my_saves.setup_logging", return_value=Mock()):
                    self.assertEqual(main(), 0)
                self.assertEqual(remote.read_bytes(), before)
                self.assertEqual(common.read_bytes(), before)
                self.assertEqual(load_config(common).games, ())
                self.assertTrue((base / RECEIPT).exists())


if __name__ == "__main__":
    unittest.main()
