from __future__ import annotations

import json
import os
import shutil
import shlex
import site
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path
from unittest.mock import patch

from core.layout import ROOT, managed_data_path, prepare_layout
from core.lock import SingleInstanceLock


class LayoutTests(unittest.TestCase):
    def prepare_runtime(self, root):
        if os.name == "nt":
            # Use the native Windows venv redirectors, not a POSIX shim that
            # cannot execute a Windows Python path under Git Bash/WSL.
            venv.EnvBuilder(with_pip=False, system_site_packages=True).create(root / "app/.venv")
            # When unittest itself runs inside a venv, its installed packages
            # are not included by system_site_packages in the temporary venv.
            dependencies = root / "app/.venv/Lib/site-packages/test-dependencies.pth"
            dependencies.write_text("\n".join(site.getsitepackages()) + "\n", encoding="utf-8")
        else:
            runtime = root / "app/.venv/bin"
            runtime.mkdir(parents=True)
            (runtime / "python").write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n', encoding="utf-8")
            (runtime / "python").chmod(0o755)

    def launch(self, script, *arguments):
        if os.name == "nt" and script.suffix == ".bat":
            # cmd /s /c needs an outer pair of quotes around the entire command,
            # in addition to quotes on the script path and individual args.
            command = subprocess.list2cmdline([str(script), *arguments])
            interpreter = subprocess.list2cmdline([os.environ.get("COMSPEC", "cmd.exe")])
            command = f'{interpreter} /d /s /c "{command}"'
        elif os.name == "nt":
            command = ["cscript.exe", "//nologo", str(script), *arguments]
        else:
            command = ["bash", str(script), *arguments]
        return subprocess.run(command, cwd=script.parent.anchor, input="\n", capture_output=True,
                              encoding="utf-8", timeout=30,
                              env={**os.environ, "SAVESYNC_TERMINAL": "1",
                                   "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})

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
            names = ("run.bat", "run_ui.vbs", "add_game.bat") if os.name == "nt" else ("run.sh", "run_ui.sh", "add_game.sh")
            for name in names:
                shutil.copy2(ROOT / name, root / name)
            self.prepare_runtime(root)
            suffix = ".bat" if os.name == "nt" else ".sh"
            for script in (root / ("run" + suffix), root / ("add_game" + suffix), root / ("app/launchers/sync_config" + suffix)):
                result = self.launch(script, "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--config", result.stdout)
            # Exercise default paths and legacy migration through the actual launcher.
            (root / "saves").mkdir()
            (root / "saves/save.sav").write_bytes(b"test save")
            (root / "config.yaml").write_text(
                "# keep this comment\nruntime: {platform: windows}\n"
                "storage: {mode: local}\npaths: {local_sync_root: shared}\n"
                "games: {game: {windows: saves}}\n", encoding="utf-8")
            result = self.launch(root / ("run" + suffix))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "shared/game/save.sav").read_bytes(), b"test save")
            self.assertTrue((root / "config/config.yaml").read_text(encoding="utf-8").startswith("# keep this comment"))
            self.assertTrue((root / "data/state/windows_game.json").exists())
            self.assertTrue((root / "data/logs").is_dir())
            with SingleInstanceLock(root / "data/.savesync.lock"):
                pass
            # Reinstallation creates only missing settings and never replaces user config.
            original = (root / "config/config.yaml").read_bytes()
            result = subprocess.run([sys.executable, str(root / "app/setup_layout.py"), "--platform", "windows"],
                                    cwd=root.parent, capture_output=True, encoding="utf-8",
                                    env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "config/config.yaml").read_bytes(), original)
            self.assertTrue((root / "config/device.yaml").exists())

    def test_only_explicit_ui_launcher_selects_the_graphical_entrypoint(self):
        with tempfile.TemporaryDirectory(prefix="save sync ") as tmp:
            root = Path(tmp).resolve()
            launchers = root / "app/launchers"
            launchers.mkdir(parents=True)
            shutil.copytree(ROOT / "app/launchers", launchers, dirs_exist_ok=True)
            names = ("run.bat", "run_ui.vbs") if os.name == "nt" else ("run.sh", "run_ui.sh")
            for name in names:
                shutil.copy2(ROOT / name, root / name)
            self.prepare_runtime(root)
            record = root / "invocation.json"
            # Exercise real launchers with harmless entrypoints in the temp
            # checkout. No UI windows, user config, or synchronization runs.
            recorder = ("import json, sys\nfrom pathlib import Path\n"
                        f"Path({str(record)!r}).write_text(json.dumps([str(Path(sys.argv[0]).resolve()), "
                        "*sys.argv[1:]], ensure_ascii=False), encoding='utf-8')\n")
            for name in ("save_sync.py", "gamemode_ui.py"):
                (root / "app" / name).write_text(recorder, encoding="utf-8")
            if os.name == "nt":
                # Wait for the harmless pythonw recorder so cleanup cannot race
                # its process. Only this temporary copy changes async to sync.
                ui = root / "run_ui.vbs"
                source = ui.read_text(encoding="utf-8")
                self.assertIn(", 0, False", source)
                ui.write_text(source.replace(", 0, False", ", 0, True"), encoding="utf-8")
                cases = (("run.bat", [], "save_sync.py"),
                         ("run.bat", ["--dry-run"], "save_sync.py"),
                         ("run.bat", ["--game", "with spaces"], "save_sync.py"),
                         ("run_ui.vbs", [], "gamemode_ui.py"))
            else:
                cases = (
                    ("run.sh", [], "save_sync.py"),
                    ("run.sh", ["--dry-run"], "save_sync.py"),
                    ("run_ui.sh", [], "gamemode_ui.py"),
                    ("run_ui.sh", ["--game", "with spaces"], "gamemode_ui.py"),
                )
            for launcher, arguments, entrypoint in cases:
                with self.subTest(launcher=launcher, arguments=arguments):
                    if record.exists():
                        record.unlink()
                    result = self.launch(root / launcher, *arguments)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(record.read_text(encoding="utf-8")),
                                     [str(root / "app" / entrypoint), *arguments])
