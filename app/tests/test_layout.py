from __future__ import annotations

import json
import logging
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

import yaml
import setup_layout

from core.config import load_config
from core.config_sync import sync_common_config
from core.layout import ROOT, managed_data_path, prepare_layout
from core.local_transport import LocalTransport
from core.lock import SingleInstanceLock


class LayoutTests(unittest.TestCase):
    @staticmethod
    def native_platform():
        return "windows" if os.name == "nt" else "linux"

    def root_launcher_names(self):
        platform = self.native_platform()
        if platform == "windows":
            return setup_layout.WINDOWS_LAUNCHERS
        return setup_layout.POSIX_LAUNCHERS

    def run_setup(self, root, platform):
        # Exercise the exact setup entrypoint used by both installers, with
        # all generated configuration/data confined to a temporary checkout.
        shutil.copytree(ROOT / "app/launchers", root / "app/launchers", dirs_exist_ok=True)
        with patch("setup_layout.ROOT", root), \
                patch("setup_layout.prepare_layout", side_effect=lambda: prepare_layout(root)), \
                patch("sys.argv", ["setup_layout.py", "--platform", platform]), patch("builtins.print"):
            setup_layout.main()

    def test_new_install_uses_valid_device_template_with_eight_scan_channels(self):
        for platform in setup_layout.PLATFORMS:
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                shutil.copytree(ROOT / "app/templates", root / "app/templates")
                self.run_setup(root, platform)
                config_path = root / "config/config.yaml"
                device = config_path.with_name("device.yaml")
                self.assertEqual(config_path.read_bytes(),
                                 (ROOT / "app/templates/config.example.yaml").read_bytes())
                self.assertEqual(device.read_bytes(),
                                 (ROOT / f"app/templates/device.{platform}.example.yaml").read_bytes())
                settings = yaml.safe_load(device.read_text(encoding="utf-8"))
                self.assertEqual(settings["runtime"]["platform"], platform)
                self.assertEqual(settings["sftp"]["scan_channels"], 8)
                self.assertEqual(settings["games"], {})
                self.assertIn("sftp_sync_root", settings["paths"])
                common = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                self.assertNotIn("scan_channels", common.get("sftp", {}))
                # Windows initially selects local storage; validate the same
                # template when the user selects SFTP, without connecting.
                settings["storage"]["mode"] = "sftp"
                device.write_text(yaml.safe_dump(settings, allow_unicode=True), encoding="utf-8")
                config = load_config(config_path)
                self.assertEqual(config.platform, platform)
                self.assertEqual(config.games, ())
                self.assertEqual(config.section("sftp")["scan_channels"], 8)

    def test_legacy_install_without_device_preserves_endpoint_and_local_bindings(self):
        for platform in setup_layout.PLATFORMS:
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                shutil.copytree(ROOT / "app/templates", root / "app/templates")
                other_platform = "steamos" if platform != "steamos" else "windows"
                legacy = {
                    "runtime": {"platform": other_platform, "dry_run": True,
                                "state_directory": "custom-state", "lock_file": "custom.lock"},
                    "storage": {"mode": "sftp"},
                    "paths": {"local_sync_root": "existing-local", "sftp_sync_root": "/existing/saves"},
                    "sftp": {"host": "vpn.example", "port": 2222, "username": "old-user",
                             "scan_channels": 2, "auth": {"type": "key", "key_file": "custom-key"}},
                    "logging": {"directory": "custom-logs", "level": "DEBUG"},
                    "notifications": {"success": True, "error": False},
                    "games": {
                        "selected": {platform: "/legacy/saves"},
                        "disabled": {platform: "/legacy/disabled", "enabled": False},
                        "other_os": {other_platform: "/other/saves"},
                        "suggestion": {"path_templates": {platform: ["/suggested/saves"]}},
                    },
                }
                previous = root / "config.yaml"
                previous.write_text("# Keep the existing common config exactly\n" +
                                    yaml.safe_dump(legacy), encoding="utf-8")
                original = previous.read_bytes()
                os.utime(previous, (1234, 1234))
                self.run_setup(root, platform)
                common = root / "config/config.yaml"
                device = root / "config/device.yaml"
                settings = yaml.safe_load(device.read_text(encoding="utf-8"))
                self.assertEqual(common.read_bytes(), original)
                self.assertEqual(common.stat().st_mtime, 1234)
                self.assertEqual(settings["runtime"], {**legacy["runtime"], "platform": platform})
                for section in ("storage", "paths"):
                    self.assertEqual(settings[section], legacy[section])
                self.assertEqual(settings["logging"], {"directory": "custom-logs"})
                self.assertNotIn("level", settings["logging"])
                self.assertEqual(load_config(common).section("logging")["level"], "DEBUG")
                self.assertEqual(settings["notifications"], {"warning": True, **legacy["notifications"]})
                for key in ("host", "port", "username"):
                    self.assertNotIn(key, settings["sftp"])
                    self.assertEqual(load_config(common).section("sftp")[key], legacy["sftp"][key])
                self.assertEqual(settings["sftp"]["scan_channels"], 2)
                self.assertEqual(settings["sftp"]["auth"]["key_file"], "custom-key")
                self.assertIn("known_hosts_file", settings["sftp"]["auth"])
                self.assertEqual(settings["games"], {
                    "selected": {"path": "/legacy/saves", "enabled": True},
                    "disabled": {"path": "/legacy/disabled", "enabled": False},
                })
                self.assertIn("# Этот файл локален для устройства", device.read_text(encoding="utf-8"))
                config = load_config(common)
                self.assertEqual(config.platform, platform)
                self.assertEqual([game.game_id for game in config.games], ["selected"])
                before = common.read_bytes(), device.read_bytes()
                self.run_setup(root, other_platform)
                self.assertEqual((common.read_bytes(), device.read_bytes()), before)

    def test_legacy_windows_root_alias_is_not_overridden_by_template_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app/templates", root / "app/templates")
            legacy = root / "config.yaml"
            legacy.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                              "paths: {windows_sync_root: existing-root}\ngames: {}\n", encoding="utf-8")
            original = legacy.read_bytes()
            self.run_setup(root, "windows")
            common = root / "config/config.yaml"
            self.assertEqual(common.read_bytes(), original)
            self.assertEqual(load_config(common).local_sync_root, "existing-root")

    def test_copied_shared_connection_still_requests_this_devices_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app/templates", root / "app/templates")
            common = root / "config.yaml"
            common.write_text("sftp: {host: server.example, port: 2222, username: player}\ngames: {}\n",
                              encoding="utf-8")
            original = common.read_bytes()
            self.run_setup(root, "linux")
            common = root / "config/config.yaml"
            self.assertEqual(common.read_bytes(), original)
            settings = yaml.safe_load(common.with_name("device.yaml").read_text(encoding="utf-8"))
            self.assertFalse(settings["setup"]["configured"])
            self.assertNotIn("host", settings["sftp"])
            self.assertEqual(settings["games"], {})

    def test_existing_shared_catalogue_suggestions_do_not_connect_a_new_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app/templates", root / "app/templates")
            common = root / "config.yaml"
            common.write_text("games: {game: {path_templates: {linux: [/suggested/saves]}}}\n",
                              encoding="utf-8")
            original = common.read_bytes()
            self.run_setup(root, "linux")
            common = root / "config/config.yaml"
            settings = yaml.safe_load((root / "config/device.yaml").read_text(encoding="utf-8"))
            self.assertEqual(common.read_bytes(), original)
            self.assertEqual(settings["games"], {})
            self.assertEqual(load_config(common).games, ())

    def test_new_install_downloads_an_existing_catalogue_and_preserves_device_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app/templates", root / "app/templates")
            shared = root / "shared"
            shared.mkdir()
            catalogue = shared / "config.yaml"
            catalogue.write_text("games: {existing: {name: Existing game}}\n", encoding="utf-8")
            os.utime(catalogue, (1000, 1000))
            self.run_setup(root, self.native_platform())
            common = root / "config/config.yaml"
            device = root / "config/device.yaml"
            profile = device.read_bytes()
            self.assertEqual(common.stat().st_mtime, 0)
            direction = sync_common_config(common, LocalTransport(shared), "config.yaml", 2,
                                           False, logging.getLogger("layout-test"))
            self.assertEqual(direction, "download")
            self.assertEqual(common.read_bytes(), catalogue.read_bytes())
            self.assertEqual(device.read_bytes(), profile)

    def test_setup_exposes_only_selected_os_launchers_and_removes_foreign_installer(self):
        all_launchers = (*setup_layout.WINDOWS_LAUNCHERS, *setup_layout.POSIX_LAUNCHERS,
                         *setup_layout.LEGACY_LAUNCHERS)
        for platform in setup_layout.PLATFORMS:
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                shutil.copytree(ROOT / "app/templates", root / "app/templates")
                for name in ("install.bat", "install.sh", *all_launchers):
                    (root / name).write_text("old generated launcher", encoding="utf-8")
                self.run_setup(root, platform)
                expected = set(setup_layout.WINDOWS_LAUNCHERS if platform == "windows" else
                               setup_layout.POSIX_LAUNCHERS)
                expected.add("install.bat" if platform == "windows" else "install.sh")
                actual = {path.name for path in root.iterdir() if path.is_file()}
                self.assertEqual(actual, expected)
                if platform != "windows":
                    self.assertTrue(all((root / name).stat().st_mode & 0o111 for name in expected))

    def test_missing_launcher_source_does_not_remove_existing_launchers_or_installer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app/launchers", root / "app/launchers")
            (root / "app/launchers/posix/manage_games.sh").unlink()
            for name in ("install.bat", "run.bat", "run.sh", *setup_layout.LEGACY_LAUNCHERS):
                (root / name).write_text(name, encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                setup_layout.install_launchers(root, "linux")
            self.assertEqual((root / "run.sh").read_text(), "run.sh")
            self.assertTrue((root / "run.bat").exists())
            self.assertTrue((root / "install.bat").exists())
            for name in setup_layout.LEGACY_LAUNCHERS:
                self.assertEqual((root / name).read_text(), name)

    def test_windows_launchers_are_ascii_crlf_even_when_sources_have_lf(self):
        with tempfile.TemporaryDirectory(prefix="save sync игры ") as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app/launchers", root / "app/launchers")
            for name in setup_layout.WINDOWS_LAUNCHERS:
                source = root / "app/launchers/windows" / name
                source.write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))
            setup_layout.install_launchers(root, "windows")
            for name in setup_layout.WINDOWS_LAUNCHERS:
                data = (root / name).read_bytes()
                self.assertTrue(data.isascii(), name)
                self.assertFalse(data.startswith(b"\xef\xbb\xbf"), name)
                self.assertNotIn(b"\n", data.replace(b"\r\n", b""), name)
            self.assertIn(b'"%SYNCMYSAVES_ROOT%\\app\\sync_my_saves.py"', (root / "run.bat").read_bytes())

    def test_reinstall_preserves_existing_device_bytes_and_selected_scan_mode(self):
        for platform in setup_layout.PLATFORMS:
            for channels in (None, 1, 2, 4, 8):
                with self.subTest(platform=platform, channels=channels), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    shutil.copytree(ROOT / "app/templates", root / "app/templates")
                    self.run_setup(root, platform)
                    config_path = root / "config/config.yaml"
                    device = config_path.with_name("device.yaml")
                    chosen = "" if channels is None else f"  scan_channels: {channels}\n"
                    original_device = (f"# Пользовательские настройки\nruntime: {{platform: {platform}}}\n"
                                       f"storage: {{mode: sftp}}\npaths: {{sftp_sync_root: /saves}}\nsftp:\n{chosen}"
                                       "  auth: {type: key, key_file: custom-key, allow_unknown_host: false}\n").encode("utf-8")
                    device.write_bytes(original_device)
                    original_config = config_path.read_bytes()
                    # Repeated setup and even selection of another template
                    # must preserve all existing settings, comments and auth.
                    self.run_setup(root, platform)
                    self.run_setup(root, "steamos" if platform == "windows" else "windows")
                    self.assertEqual(device.read_bytes(), original_device)
                    self.assertEqual(config_path.read_bytes(), original_config)
                    config = load_config(config_path)
                    self.assertEqual(config.section("sftp").get("scan_channels", 1),
                                     1 if channels is None else channels)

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

    def launch(self, script, *arguments, extra_env=None):
        if script.name == "install.sh" and sys.platform != "linux" and "--platform" not in arguments:
            arguments = ("--platform", "linux", *arguments)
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
                              env={**os.environ, "SYNCMYSAVES_TERMINAL": "1",
                                   "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                                   **(extra_env or {})})

    def test_installers_work_from_another_directory_preserve_settings_and_stop_on_failure(self):
        with tempfile.TemporaryDirectory(prefix="save sync installer ") as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app", root / "app", ignore=shutil.ignore_patterns(".venv", "__pycache__"))
            for name in ("install.bat", "install.sh"):
                shutil.copy2(ROOT / name, root / name)
            self.prepare_runtime(root)
            # Replace only pip's network operations. Exercise the real installer,
            # setup script and templates using the temporary project runtime.
            pip = root / "pip"
            pip.mkdir()
            (pip / "__init__.py").write_text("", encoding="utf-8")
            (pip / "__main__.py").write_text(
                "import json, sys\nfrom pathlib import Path\n"
                "root = Path(__file__).resolve().parent.parent\n"
                "with (root / 'pip-commands.jsonl').open('a', encoding='utf-8') as log:\n"
                "    log.write(json.dumps([str(Path.cwd()), *sys.argv[1:]]) + '\\n')\n"
                "if sys.argv[1:3] == ['show', 'pygame']: sys.exit(1)\n"
                "sys.exit(23 if (root / 'pip-failure').exists() else 0)\n", encoding="utf-8")
            installer = root / ("install.bat" if os.name == "nt" else "install.sh")
            env = {"PYTHONPATH": str(root)}
            platform = self.native_platform()
            (root / "pip-failure").touch()
            result = self.launch(installer, extra_env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((root / "install.bat").exists())
            self.assertTrue((root / "install.sh").exists())
            self.assertFalse((root / "config/device.yaml").exists())
            (root / "pip-failure").unlink()
            result = self.launch(installer, extra_env=env)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            device = root / "config/device.yaml"
            self.assertEqual(yaml.safe_load(device.read_text(encoding="utf-8"))["runtime"]["platform"], platform)
            self.assertFalse((root / ("install.sh" if os.name == "nt" else "install.bat")).exists())
            self.assertTrue(all((root / name).is_file() for name in self.root_launcher_names()))
            common = root / "config/config.yaml"
            common.write_text("# Keep user config\ngames: {}\n", encoding="utf-8")
            before = common.read_bytes(), device.read_bytes()
            result = self.launch(installer, extra_env=env)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual((common.read_bytes(), device.read_bytes()), before)
            commands = [json.loads(line) for line in (root / "pip-commands.jsonl").read_text().splitlines()]
            self.assertTrue(all(command[0] == str(root) for command in commands))
            self.assertIn([str(root), "install", "--only-binary=:all:", "-r", "app/requirements.txt"], commands)
            (root / "pip-failure").touch()
            result = self.launch(installer, extra_env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Установка успешно завершена", result.stdout)
            self.assertEqual((common.read_bytes(), device.read_bytes()), before)
            if os.name != "nt":
                (root / "pip-failure").unlink()
                for selected in ("linux", "steamos"):
                    with self.subTest(override=selected):
                        device.unlink()
                        result = self.launch(installer, "--platform", selected, extra_env=env)
                        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                        settings = yaml.safe_load(device.read_text(encoding="utf-8"))
                        self.assertEqual(settings["runtime"]["platform"], selected)
                        self.assertEqual(common.read_bytes(), before[0])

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
            self.assertTrue((root / "config/config.yaml.savesync.bak").exists())
            prepare_layout(root)
            self.assertEqual(len(list((root / "config/history").iterdir())), 1)
            with patch("core.layout.ROOT", root):
                for name in ("state", "logs", "backups", ".syncmysaves.lock"):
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
        with tempfile.TemporaryDirectory(prefix="save sync игры ") as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app", root / "app", ignore=shutil.ignore_patterns(".venv", "__pycache__"))
            setup_layout.install_launchers(root, self.native_platform())
            self.prepare_runtime(root)
            suffix = ".bat" if os.name == "nt" else ".sh"
            for name, arguments in (("run" + suffix, ["--help"]),
                                    ("manage_games" + suffix, ["--help"]),
                                    ("run" + suffix, ["--config-sync-only", "--help"])):
                result = self.launch(root / name, *arguments)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--config", result.stdout)
            # Exercise default paths and legacy migration through the actual launcher.
            (root / "saves").mkdir()
            (root / "shared").mkdir()
            (root / "saves/save.sav").write_bytes(b"test save")
            (root / "config.yaml").write_text(
                "# keep this comment\nruntime: {platform: windows}\n"
                "storage: {mode: local}\npaths: {local_sync_root: shared}\n"
                "games: {game: {windows: saves}}\n", encoding="utf-8")
            result = self.launch(root / ("run" + suffix))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "shared/game/save.sav").read_bytes(), b"test save")
            self.assertTrue((root / "config/config.yaml").read_text(encoding="utf-8").startswith("# keep this comment"))
            self.assertEqual(len(list((root / "data/state").glob("windows*_game.json"))), 1)
            self.assertTrue((root / "data/logs").is_dir())
            with SingleInstanceLock(root / "data/.syncmysaves.lock"):
                pass
            # Reinstallation creates only missing settings and never replaces user config.
            original = (root / "config/config.yaml").read_bytes()
            result = subprocess.run([sys.executable, str(root / "app/setup_layout.py"), "--platform", self.native_platform()],
                                    cwd=root.parent, capture_output=True, encoding="utf-8",
                                    env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "config/config.yaml").read_bytes(), original)
            self.assertTrue((root / "config/device.yaml").exists())
            # Config-only synchronization uses the public console entrypoint.
            # A dry run must not sync game files or change either config copy.
            common = root / "config/config.yaml"
            (root / "config/device.yaml").write_text(
                "runtime: {platform: windows}\nstorage: {mode: local}\n"
                "paths: {local_sync_root: shared}\n", encoding="utf-8")
            text = common.read_text(encoding="utf-8")
            common.write_text(text + "\nconfig_sync: {enabled: true}\n", encoding="utf-8")
            before = common.read_bytes()
            (root / "saves/save.sav").write_bytes(b"changed save")
            result = self.launch(root / ("run" + suffix), "--config-sync-only", "--dry-run")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("будет отправлен", result.stdout)
            self.assertEqual(common.read_bytes(), before)
            self.assertFalse((root / "shared/.syncmysaves/config.yaml").exists())
            self.assertEqual((root / "shared/game/save.sav").read_bytes(), b"test save")

    def test_run_disables_completion_for_success_errors_and_downloaded_policy_but_manage_keeps_it(self):
        import time

        with tempfile.TemporaryDirectory(prefix="save sync quiet run ") as tmp:
            root = Path(tmp).resolve()
            shutil.copytree(ROOT / "app", root / "app", ignore=shutil.ignore_patterns(".venv", "__pycache__"))
            setup_layout.install_launchers(root, self.native_platform())
            self.prepare_runtime(root)
            shared = root / "shared"
            shared.mkdir()
            profiles = root / "profiles"
            profiles.mkdir()
            common = profiles / "custom config.yaml"
            device = profiles / "this device.yaml"
            logdir = root / "private logs"
            local = {"runtime": {"platform": self.native_platform()}, "storage": {"mode": "local"},
                     "paths": {"local_sync_root": str(shared)}, "logging": {"directory": str(logdir)},
                     "notifications": {"success": False, "warning": False, "error": False}, "games": {}}
            device.write_text(yaml.safe_dump(local), encoding="utf-8")
            common.write_text("console: {wait_on_exit: false}\ngames: {}\n", encoding="utf-8")
            arguments = ["--config", str(common), "--device-config", device.name]

            def launch(mode, *extra):
                if os.name == "nt":
                    return self.launch(root / ("run.bat" if mode == "sync" else "manage_games.bat"),
                                       *arguments, *extra)
                return self.launch(root / "app/launchers/terminal_wrapper.sh",
                                   str(root / "app/launchers/launch.sh"), mode, *arguments, *extra)

            for missing_root, code in ((False, 0), (True, 3)):
                local["paths"]["local_sync_root"] = str(root / "missing") if missing_root else str(shared)
                device.write_text(yaml.safe_dump(local), encoding="utf-8")
                started = time.monotonic()
                result = launch("sync")
                with self.subTest(missing_root=missing_root):
                    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                    self.assertNotIn("Окно закроется", result.stdout)
                    self.assertNotIn("Операция завершилась с ошибкой", result.stdout)
                    self.assertNotIn("Нажмите Enter", result.stdout)
                    if os.name != "nt":
                        self.assertLess(time.monotonic() - started, 4.5)
            self.assertIn("Общая папка недоступна", (logdir / "syncmysaves.log").read_text(encoding="utf-8"))

            result = launch("manage", "--unknown")
            self.assertEqual(result.returncode, 2)
            self.assertIn("Операция завершилась с ошибкой (код 2)", result.stdout)

            local["paths"]["local_sync_root"] = str(shared)
            device.write_text(yaml.safe_dump(local), encoding="utf-8")
            common.write_text("config_sync: {enabled: true}\nconsole: {wait_on_exit: true}\ngames: {}\n", encoding="utf-8")
            remote = shared / ".syncmysaves/config.yaml"
            remote.parent.mkdir()
            remote.write_text("# shared completion rule\nconfig_sync: {enabled: true}\n"
                              "console: {wait_on_exit: false}\ngames: {}\n", encoding="utf-8")
            os.utime(common, (1000, 1000))
            os.utime(remote, (2000, 2000))
            result = launch("sync")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(common.read_bytes(), remote.read_bytes())
            self.assertNotIn("Окно закроется", result.stdout)

    def test_only_explicit_ui_launcher_selects_the_graphical_entrypoint(self):
        with tempfile.TemporaryDirectory(prefix="save sync ") as tmp:
            root = Path(tmp).resolve()
            launchers = root / "app/launchers"
            launchers.mkdir(parents=True)
            shutil.copytree(ROOT / "app/launchers", launchers, dirs_exist_ok=True)
            setup_layout.install_launchers(root, self.native_platform())
            self.prepare_runtime(root)
            record = root / "invocation.json"
            # Exercise real launchers with harmless entrypoints in the temp
            # checkout. No UI windows, user config, or synchronization runs.
            recorder = ("import json, sys\nfrom pathlib import Path\n"
                        f"Path({str(record)!r}).write_text(json.dumps([str(Path(sys.argv[0]).resolve()), "
                        "*sys.argv[1:]], ensure_ascii=False), encoding='utf-8')\n")
            for name in ("sync_my_saves.py", "gamemode_ui.py"):
                (root / "app" / name).write_text(recorder, encoding="utf-8")
            if os.name == "nt":
                # Wait for the harmless pythonw recorder so cleanup cannot race
                # its process. Only this temporary copy changes async to sync.
                ui = root / "run_ui.vbs"
                source = ui.read_text(encoding="utf-8")
                self.assertIn(", 0, False", source)
                ui.write_text(source.replace(", 0, False", ", 0, True"), encoding="utf-8")
                cases = (("run.bat", [], "sync_my_saves.py"),
                         ("run.bat", ["--dry-run"], "sync_my_saves.py"),
                         ("run.bat", ["--game", "with spaces"], "sync_my_saves.py"),
                         ("run_ui.vbs", [], "gamemode_ui.py"))
            else:
                suffix = ".sh"
                cases = (
                    ("run" + suffix, [], "sync_my_saves.py"),
                    ("run" + suffix, ["--dry-run"], "sync_my_saves.py"),
                    ("run_ui" + suffix, [], "gamemode_ui.py"),
                    ("run_ui" + suffix, ["--game", "with spaces"], "gamemode_ui.py"),
                )
            for launcher, arguments, entrypoint in cases:
                with self.subTest(launcher=launcher, arguments=arguments):
                    if record.exists():
                        record.unlink()
                    result = self.launch(root / launcher, *arguments)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if launcher == "run.bat":
                        self.assertIn("Готово. Окно закроется автоматически через 5 секунд.", result.stdout)
                        self.assertNotIn("This window", result.stdout)
                    self.assertEqual(json.loads(record.read_text(encoding="utf-8")),
                                     [str(root / "app" / entrypoint), *arguments])
            if os.name == "nt":
                (root / "app/sync_my_saves.py").write_text(recorder + "\nraise SystemExit(23)\n", encoding="utf-8")
                result = self.launch(root / "run.bat")
                self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
                self.assertIn("Операция завершилась с ошибкой (код 23).", result.stdout)
                self.assertNotIn("Готово. Окно закроется", result.stdout)
