from __future__ import annotations

import os
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.layout import ROOT, managed_data_path, prepare_layout
from core.lock import SingleInstanceLock


class LayoutTests(unittest.TestCase):
    def test_migration_preserves_configs_state_and_old_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("config.yaml", "device.yaml", "config.yaml.savesync.bak"):
                (root / name).write_text(f"# comment in {name}\n", encoding="utf-8")
            for name in ("state", "backups", "logs"):
                (root / name).mkdir()
                (root / name / "keep.txt").write_text(name)
            config = prepare_layout(root)
            self.assertEqual(config.read_text(), "# comment in config.yaml\n")
            self.assertFalse((root / "config.yaml").exists())
            for name in ("state", "backups", "logs"):
                self.assertEqual((root / "data" / name / "keep.txt").read_text(), name)
            self.assertEqual(len(list((root / "config/history").iterdir())), 1)
            self.assertFalse((root / "config/config.yaml.savesync.bak").exists())
            prepare_layout(root)
            self.assertEqual(len(list((root / "config/history").iterdir())), 1)
            with patch("core.layout.ROOT", root):
                for name in ("state", "logs", "backups", ".savesync.lock"):
                    self.assertEqual(managed_data_path(config.parent, "./" + name), root / "data" / name)
                    self.assertEqual(managed_data_path(config.parent, str(root / name)), root / "data" / name)
                self.assertEqual(managed_data_path(config.parent, "custom"), root / "custom")

    def test_migration_does_not_overwrite_two_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "config").mkdir()
            (root / "config.yaml").write_text("old")
            (root / "config/config.yaml").write_text("new")
            with self.assertRaises(RuntimeError):
                prepare_layout(root)
            self.assertEqual((root / "config.yaml").read_text(), "old")
            self.assertEqual((root / "config/config.yaml").read_text(), "new")

    def test_existing_custom_config_keeps_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            self.assertEqual(managed_data_path(directory, "./state"), directory / "state")

    def test_launchers_work_from_another_directory_and_with_spaces(self):
        with tempfile.TemporaryDirectory(prefix="save sync ") as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app", root / "app", ignore=shutil.ignore_patterns(".venv", "__pycache__", "legacy_pycache"))
            for name in ("run.sh", "run_ui.sh", "add_game.sh"):
                shutil.copy2(ROOT / name, root / name)
            runtime = root / "app/.venv/bin"
            runtime.mkdir(parents=True)
            (runtime / "python").write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
            (runtime / "python").chmod(0o755)
            for script in (root / "run.sh", root / "add_game.sh", root / "app/launchers/sync_config.sh"):
                result = subprocess.run(["bash", str(script), "--help"], cwd="/", env={**os.environ, "SAVESYNC_TERMINAL": "1"}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--config", result.stdout)
            # Exercise default paths and legacy migration through the actual launcher.
            (root / "saves").mkdir()
            (root / "saves/save.sav").write_bytes(b"test save")
            (root / "config.yaml").write_text(
                "# keep this comment\nruntime: {platform: windows}\n"
                "storage: {mode: local}\npaths: {local_sync_root: shared}\n"
                "games: {game: {windows: saves}}\n", encoding="utf-8")
            result = subprocess.run(["bash", str(root / "run.sh")],
                                    cwd="/", env={**os.environ, "SAVESYNC_TERMINAL": "1"}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "shared/game/save.sav").read_bytes(), b"test save")
            self.assertTrue((root / "config/config.yaml").read_text().startswith("# keep this comment"))
            self.assertTrue((root / "data/state/windows_game.json").exists())
            self.assertTrue((root / "data/logs").is_dir())
            with SingleInstanceLock(root / "data/.savesync.lock"):
                pass
            # Reinstallation creates only missing settings and never replaces user config.
            original = (root / "config/config.yaml").read_bytes()
            result = subprocess.run([sys.executable, str(root / "app/setup_layout.py"), "--platform", "windows"],
                                    cwd="/", capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "config/config.yaml").read_bytes(), original)
            self.assertTrue((root / "config/device.yaml").exists())

    def test_only_explicit_ui_launcher_selects_the_graphical_entrypoint(self):
        with tempfile.TemporaryDirectory(prefix="save sync ") as tmp:
            root = Path(tmp).resolve()
            launchers = root / "app/launchers"
            launchers.mkdir(parents=True)
            shutil.copy2(ROOT / "app/launchers/launch.sh", launchers / "launch.sh")
            for name in ("run.sh", "run_ui.sh"):
                shutil.copy2(ROOT / name, root / name)
            runtime = root / "app/.venv/bin"
            runtime.mkdir(parents=True)
            (runtime / "python").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            (runtime / "python").chmod(0o755)
            for launcher, arguments, entrypoint in (
                ("run.sh", [], "save_sync.py"),
                ("run.sh", ["--dry-run"], "save_sync.py"),
                ("run_ui.sh", [], "gamemode_ui.py"),
                ("run_ui.sh", ["--game", "with spaces"], "gamemode_ui.py"),
            ):
                with self.subTest(launcher=launcher, arguments=arguments):
                    result = subprocess.run(["bash", str(root / launcher), *arguments], cwd="/",
                                            env={**os.environ, "SAVESYNC_TERMINAL": "1"},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [str(root / "app" / entrypoint), *arguments])
