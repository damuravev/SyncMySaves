from __future__ import annotations

import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko
import yaml

from manage_games import main as manage_games
from core.connection_setup import ensure_connection_setup
from core.credentials import restore_secrets
from core.errors import ConfigError, TransportError
from core.layout import ROOT
from core.sftp_client import ConfirmHostKeyPolicy
from sync_my_saves import main as run


class FirstRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()

    def profile(self, name="device", platform="windows"):
        root = self.root / name
        root.mkdir()
        common = root / "config.yaml"
        shutil.copy2(ROOT / "app/templates/config.example.yaml", common)
        os.utime(common, (0, 0))
        shutil.copy2(ROOT / f"app/templates/device.{platform}.example.yaml", root / "device.yaml")
        return common

    def invoke_manage(self, common, answers):
        output = io.StringIO()
        with patch("sys.argv", ["manage_games", "--config", str(common)]), \
                patch("builtins.input", side_effect=answers), redirect_stdout(output), redirect_stderr(output):
            result = manage_games()
        return result, output.getvalue()

    def test_five_devices_set_up_and_reuse_catalogue_without_commands(self):
        first = self.profile("first")
        saves = self.root / "saves-first"
        saves.mkdir()
        (saves / "slot.sav").write_text("save from first PC")
        result, output = self.invoke_manage(first, ["1", str(self.shared), "My Game", str(saves)])
        self.assertEqual(result, 0, output)
        catalog = self.shared / ".syncmysaves/config.yaml"
        game_id = next(iter(yaml.safe_load(catalog.read_text())["games"]))
        self.assertTrue((self.shared / game_id).is_dir())
        with patch("sys.argv", ["run", "--config", str(first)]), patch("sync_my_saves.setup_logging", return_value=Mock()):
            self.assertEqual(run(), 0)
        device_bytes = first.with_name("device.yaml").read_bytes()
        for index, platform in enumerate(("windows", "steamos", "linux", "windows"), 2):
            with self.subTest(device=index, platform=platform):
                common = self.profile(f"device-{index}", platform)
                local = self.root / f"saves-{index}"
                local.mkdir()
                result, output = self.invoke_manage(common, ["1", str(self.shared), "1", str(local)])
                self.assertEqual(result, 0, output)
                self.assertIn("My Game", output)
                device = yaml.safe_load(common.with_name("device.yaml").read_text())
                self.assertEqual(device["games"][game_id]["path"], str(local))
                with patch("sys.argv", ["run", "--config", str(common)]), patch("sync_my_saves.setup_logging", return_value=Mock()):
                    self.assertEqual(run(), 0)
                self.assertEqual((local / "slot.sav").read_text(), "save from first PC")
        self.assertEqual(first.with_name("device.yaml").read_bytes(), device_bytes)
        self.assertEqual(len(yaml.safe_load(catalog.read_text())["games"]), 1)

    def test_catalogue_failure_stops_before_menu_or_edits(self):
        common = self.profile()
        device = yaml.safe_load(common.with_name("device.yaml").read_text())
        device["setup"]["configured"] = True
        device["paths"]["local_sync_root"] = str(self.root / "not-connected")
        common.with_name("device.yaml").write_text(yaml.safe_dump(device))
        before = common.read_bytes(), common.with_name("device.yaml").read_bytes()
        result, output = self.invoke_manage(common, [])
        self.assertEqual(result, 1)
        self.assertIn("Общая папка недоступна", output)
        self.assertEqual((common.read_bytes(), common.with_name("device.yaml").read_bytes()), before)

    def test_first_run_downloads_catalogue_without_a_separate_command(self):
        common = self.profile()
        catalogue = self.shared / ".syncmysaves/config.yaml"
        catalogue.parent.mkdir()
        catalogue.write_text("config_sync: {enabled: true}\ngames: {game: {name: Shared Game}}\n")
        with patch("sys.argv", ["run", "--config", str(common)]), \
                patch("builtins.input", side_effect=["1", str(self.shared)]), \
                patch("sync_my_saves.setup_logging", return_value=Mock()), redirect_stdout(io.StringIO()):
            self.assertEqual(run(), 0)
        self.assertEqual(common.read_bytes(), catalogue.read_bytes())
        self.assertEqual(yaml.safe_load(common.with_name("device.yaml").read_text())["games"], {})

    def test_failed_publication_keeps_local_edits_for_retry(self):
        common = self.profile()
        from core.config_sync import exchange_catalogue
        calls = [0]

        def disconnect_after_edit(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise TransportError("offline")
            return exchange_catalogue(*args, **kwargs)

        with patch("manage_games.exchange_catalogue", side_effect=disconnect_after_edit):
            result, output = self.invoke_manage(common, ["1", str(self.shared), "My Game", str(self.root / "saves")])
        self.assertEqual(result, 1)
        self.assertIn("остаются на устройстве", output)
        self.assertEqual(len(yaml.safe_load(common.read_text())["games"]), 1)
        self.assertEqual(len(yaml.safe_load(common.with_name("device.yaml").read_text())["games"]), 1)

    def test_sftp_setup_validates_connection_and_closes_both_clients(self):
        common = self.profile(platform="steamos")
        ssh, client = Mock(), Mock()
        client.normalize.return_value = "/home/player/saves"
        client.stat.return_value.st_mode = stat.S_IFDIR | 0o700
        with patch("builtins.input", side_effect=["2", "server", "player", "", "", "1"]), \
                patch("core.connection_setup.getpass", return_value="private-password"), \
                patch("core.connection_setup.connect_sftp", return_value=(ssh, client)) as connect, \
                redirect_stdout(io.StringIO()):
            ensure_connection_setup(common)
        device = yaml.safe_load(common.with_name("device.yaml").read_text())
        self.assertTrue(device["setup"]["configured"])
        self.assertEqual(device["paths"]["sftp_sync_root"], "/home/player/saves")
        self.assertEqual(restore_secrets(device, common.parent)["sftp"]["auth"]["password"], "private-password")
        self.assertNotIn("private-password", common.with_name("device.yaml").read_text())
        self.assertFalse(device["sftp"]["auth"]["allow_unknown_host"])
        shared = yaml.safe_load(common.read_text())["sftp"]
        self.assertEqual((shared["host"], shared["port"], shared["username"]), ("server", 22, "player"))
        for key in ("host", "port", "username"):
            self.assertNotIn(key, device["sftp"])
        self.assertEqual(common.stat().st_mtime, 0)
        self.assertIn("confirm_host_key", connect.call_args.kwargs)
        self.assertNotIn("private-password", common.read_text())
        client.close.assert_called_once()
        ssh.close.assert_called_once()

    def test_failed_setup_and_noninteractive_setup_leave_profile_untouched(self):
        common = self.profile()
        device = common.with_name("device.yaml")
        original = device.read_bytes()
        with patch("builtins.input", side_effect=["1", ""]), redirect_stdout(io.StringIO()):
            with self.assertRaises(ConfigError):
                ensure_connection_setup(common)
        self.assertEqual(device.read_bytes(), original)
        with self.assertRaises(ConfigError), patch("builtins.input", side_effect=AssertionError("prompt")):
            ensure_connection_setup(common, allow_prompt=False)
        self.assertEqual(device.read_bytes(), original)

    def test_sftp_setup_reuses_shared_parameters_and_keeps_user_comments(self):
        common = self.profile(platform="linux")
        common.write_text("sftp:\n  # host: alternate.example\n"
                          "  host: 'main.example' # my server\n"
                          "  port: 2222 # SSH port\n  username: player\ngames: {}\n")
        os.utime(common, (1000, 1000))
        ssh, client = Mock(), Mock()
        client.normalize.return_value = "/home/player/saves"
        client.stat.return_value.st_mode = stat.S_IFDIR | 0o700
        with patch("builtins.input", side_effect=["2", "", "", "", "", "1"]), \
                patch("core.connection_setup.getpass", return_value="private"), \
                patch("core.connection_setup.connect_sftp", return_value=(ssh, client)) as connect, \
                redirect_stdout(io.StringIO()):
            ensure_connection_setup(common)
        settings = connect.call_args.args[0]
        self.assertEqual((settings["host"], settings["port"], settings["username"]),
                         ("main.example", 2222, "player"))
        for comment in ("# host: alternate.example", "# my server", "# SSH port"):
            self.assertIn(comment, common.read_text())
        self.assertNotIn("private", common.read_text())
        self.assertEqual(common.stat().st_mtime, 1000)

    def test_sftp_setup_failure_closes_connection_and_does_not_save_credentials(self):
        for stage in ("folder", "close"):
            with self.subTest(stage=stage):
                common = self.profile(f"failure-{stage}", platform="steamos")
                original = common.with_name("device.yaml").read_bytes()
                ssh, client = Mock(), Mock()
                client.normalize.return_value = "/home/user/saves"
                client.stat.return_value.st_mode = stat.S_IFDIR | 0o700
                if stage == "folder":
                    client.stat.side_effect = FileNotFoundError("missing")
                else:
                    client.close.side_effect = OSError("close failed")
                with patch("builtins.input", side_effect=["2", "server", "player", "", "", "1"]), \
                        patch("core.connection_setup.getpass", return_value="private-password"), \
                        patch("core.connection_setup.connect_sftp", return_value=(ssh, client)), \
                        redirect_stdout(io.StringIO()), self.assertRaises(OSError):
                    ensure_connection_setup(common)
                self.assertEqual(common.with_name("device.yaml").read_bytes(), original)
                client.close.assert_called_once()
                ssh.close.assert_called_once()
    def test_host_key_requires_consent_and_preserves_existing_known_hosts(self):
        key = paramiko.RSAKey.generate(1024)
        known_hosts = self.root / ".ssh/known_hosts"
        client = paramiko.SSHClient()
        reject = Mock(return_value=False)
        with self.assertRaises(paramiko.SSHException):
            ConfirmHostKeyPolicy(reject, known_hosts).missing_host_key(client, "server", key)
        self.assertFalse(known_hosts.exists())
        self.assertTrue(reject.call_args.args[1].startswith("SHA256:"))
        known_hosts.parent.mkdir()
        known_hosts.write_text(f"old-server {key.get_name()} {key.get_base64()}\n")
        client.load_host_keys(str(known_hosts))
        ConfirmHostKeyPolicy(lambda *_: True, known_hosts).missing_host_key(client, "server", key)
        hosts = paramiko.HostKeys(str(known_hosts))
        self.assertTrue(hosts.check("old-server", key))
        self.assertTrue(hosts.check("server", key))


@unittest.skipIf(os.name == "nt", "Desktop shell launch is a Linux entrypoint")
class DesktopInstallTests(unittest.TestCase):
    def test_install_opens_terminal_from_desktop_handles_zip_permissions_and_preserves_exit_status(self):
        for terminal in ("konsole", "gnome-terminal", "xfce4-terminal", "x-terminal-emulator", "xterm"):
            for exit_code in (0, 23):
                with self.subTest(terminal=terminal, exit_code=exit_code), \
                        tempfile.TemporaryDirectory(prefix="save sync desktop ") as tmp:
                    root = Path(tmp)
                    shutil.copy2(ROOT / "install.sh", root / "install.sh")
                    shutil.copytree(ROOT / "app/launchers", root / "app/launchers")
                    installers = root / "app/installers"
                    installers.mkdir()
                    (installers / "unix.sh").write_text(f'printf "argument: %s\\n" "$@"\nexit {exit_code}\n')
                    for script in root.rglob("*.sh"):
                        script.chmod(0o644)
                    bin_dir = root / "bin"
                    bin_dir.mkdir()
                    for command in ("bash", "env", "dirname"):
                        (bin_dir / command).symlink_to(shutil.which(command))
                    # The wait is checked separately; keep the terminal matrix fast.
                    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
                    (bin_dir / "sleep").chmod(0o755)
                    fake_terminal = bin_dir / terminal
                    fake_terminal.write_text(f"#!{sys.executable}\n" +
                        "import subprocess, sys\nargs=sys.argv[1:]\n"
                        "while args[0] in ('-e','--wait','--','--disable-server','-x'): args.pop(0)\n"
                        "raise SystemExit(subprocess.run(args).returncode)\n")
                    fake_terminal.chmod(0o755)
                    result = subprocess.run([shutil.which("bash"), str(root / "install.sh"), "with spaces"],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                        env={**os.environ, "PATH": str(bin_dir), "SYNCMYSAVES_TERMINAL": ""})
                    self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
                    self.assertIn("argument: with spaces", result.stdout)
                    self.assertIn("5 секунд" if exit_code == 0 else "код 23", result.stdout)


if __name__ == "__main__":
    unittest.main()
