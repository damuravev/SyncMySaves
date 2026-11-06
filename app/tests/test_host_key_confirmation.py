from __future__ import annotations

import base64
import hashlib
import io
import os
import socket
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko
import yaml

from core.connection_setup import confirm_server
from core.errors import TransportError
from core.sftp_client import connect_sftp
from manage_games import main as manage_games
from sync_my_saves import main as run
from test_sftp_transport import FilesystemServer, TestSSHServer


class PasswordServer(TestSSHServer):
    auth_attempts = 0

    def check_auth_password(self, username, password):
        self.auth_attempts += 1
        return paramiko.AUTH_SUCCESSFUL


@contextmanager
def host_server(root, key):
    client_socket, server_socket = socket.socketpair()
    server = paramiko.Transport(server_socket)
    authentication = PasswordServer()
    try:
        server.add_server_key(key)
        server.set_subsystem_handler("sftp", paramiko.SFTPServer, FilesystemServer, root=root)
        server.start_server(event=threading.Event(), server=authentication)
        with patch("core.sftp_client.sys", platform="win32"), \
                patch("core.sftp_client.socket.create_connection", return_value=client_socket) as create:
            yield authentication, create
    finally:
        client_socket.close()
        server.close()


class HostKeyConfirmationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = paramiko.RSAKey.generate(1024)
        cls.other_key = paramiko.RSAKey.generate(1024)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.storage = self.root / "storage"
        self.storage.mkdir()
        self.known_hosts = self.root / ".ssh/known_hosts"
        self.known_hosts.parent.mkdir()
        self.known_hosts.write_text(
            f"old-server {self.key.get_name()} {self.key.get_base64()}\n", encoding="utf-8")
        self.settings = {
            "host": "new-server", "port": 2222, "username": "player",
            "retries": 3, "retry_delay_seconds": 0,
            "auth": {"type": "password", "password": "secret",
                     "known_hosts_file": str(self.known_hosts)},
        }

    def connect(self, confirm=confirm_server):
        ssh, sftp = connect_sftp(self.settings, Mock(), confirm_host_key=confirm)
        sftp.close()
        ssh.close()

    def test_new_address_is_confirmed_once_and_preserves_default_and_custom_host_files(self):
        for use_default in (False, True):
            with self.subTest(default=use_default):
                if use_default:
                    self.settings["auth"].pop("known_hosts_file")
                    # Start again with just the old address in the default file.
                    self.known_hosts.write_text(
                        f"old-server {self.key.get_name()} {self.key.get_base64()}\n")
                with patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}):
                    with host_server(self.storage, self.key) as (authentication, create), \
                            patch("builtins.input", return_value="да") as answer, \
                            redirect_stdout(io.StringIO()) as output:
                        self.connect()
                        answer.assert_called_once()
                        create.assert_called_once()
                        self.assertEqual(authentication.auth_attempts, 1)
                        fingerprint = "SHA256:" + base64.b64encode(
                            hashlib.sha256(self.key.asbytes()).digest()).decode().rstrip("=")
                        self.assertIn(fingerprint, output.getvalue())
                        self.assertIn("[new-server]:2222", output.getvalue())
                    hosts = paramiko.HostKeys(str(self.known_hosts))
                    self.assertTrue(hosts.check("old-server", self.key))
                    self.assertTrue(hosts.check("[new-server]:2222", self.key))
                    with host_server(self.storage, self.key), patch("builtins.input") as answer:
                        self.connect()
                        answer.assert_not_called()

    def test_decline_empty_answer_and_closed_input_stop_without_retry_or_authentication(self):
        for response in ("нет", "", EOFError(), OSError("closed input")):
            with self.subTest(response=response):
                before = self.known_hosts.read_bytes()
                options = {"side_effect": response} if isinstance(response, Exception) else {"return_value": response}
                with host_server(self.storage, self.key) as (authentication, create), \
                        patch("builtins.input", **options) as answer, redirect_stdout(io.StringIO()):
                    with self.assertRaises(TransportError):
                        self.connect()
                    answer.assert_called_once()
                    create.assert_called_once()
                    self.assertEqual(authentication.auth_attempts, 0)
                self.assertEqual(self.known_hosts.read_bytes(), before)

    def test_changed_key_is_rejected_without_confirmation_or_replacement(self):
        with self.known_hosts.open("a") as stream:
            stream.write(f"[new-server]:2222 {self.other_key.get_name()} {self.other_key.get_base64()}\n")
        before = self.known_hosts.read_bytes()
        with host_server(self.storage, self.key) as (authentication, create), patch("builtins.input") as answer:
            with self.assertRaisesRegex(TransportError, "не совпадает с сохранённым"):
                self.connect()
            answer.assert_not_called()
            create.assert_called_once()
            self.assertEqual(authentication.auth_attempts, 0)
        self.assertEqual(self.known_hosts.read_bytes(), before)

    def test_without_interaction_unknown_host_has_actionable_error_and_is_not_saved(self):
        before = self.known_hosts.read_bytes()
        with host_server(self.storage, self.key) as (authentication, create), patch("builtins.input") as answer:
            with self.assertRaisesRegex(TransportError, "manage_games"):
                self.connect(confirm=None)
            answer.assert_not_called()
            create.assert_called_once()
            self.assertEqual(authentication.auth_attempts, 0)
        self.assertEqual(self.known_hosts.read_bytes(), before)

    def test_host_file_write_failure_stops_without_retry_or_authentication(self):
        before = self.known_hosts.read_bytes()
        with host_server(self.storage, self.key) as (authentication, create), \
                patch("builtins.input", return_value="да") as answer, \
                patch.object(paramiko.SSHClient, "save_host_keys", side_effect=PermissionError("read only")), \
                redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(TransportError, "Не удалось сохранить ключ"):
                self.connect()
            answer.assert_called_once()
            create.assert_called_once()
            self.assertEqual(authentication.auth_attempts, 0)
        self.assertEqual(self.known_hosts.read_bytes(), before)

    def profile(self):
        common = self.root / "config.yaml"
        common.write_text(yaml.safe_dump({
            "sftp": {key: value for key, value in self.settings.items() if key != "auth"},
            "config_sync": {"enabled": True}, "games": {},
        }))
        common.with_name("device.yaml").write_text(yaml.safe_dump({
            "setup": {"configured": True}, "runtime": {"platform": "linux"},
            "storage": {"mode": "sftp"}, "paths": {"sftp_sync_root": "/"},
            "sftp": {"auth": self.settings["auth"]},
        }))
        return common

    def test_run_and_manage_games_continue_in_the_same_launch_after_confirmation(self):
        common = self.profile()
        saves = self.root / "saves"
        saves.mkdir()
        for entrypoint, arguments in ((run, ["run"]), (run, ["run", "--config-sync-only"]),
                                      (manage_games, ["manage_games", "--name", "Игра", "--path", str(saves)])):
            with self.subTest(entrypoint=arguments[0]):
                self.known_hosts.write_text(f"old-server {self.key.get_name()} {self.key.get_base64()}\n")
                with host_server(self.storage, self.key), \
                        patch("sys.argv", arguments + ["--config", str(common)]), \
                        patch("sync_my_saves.setup_logging", return_value=Mock()), \
                        patch("builtins.input", return_value="да") as answer, \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(entrypoint(), 0)
                    answer.assert_called_once()
                self.assertTrue(paramiko.HostKeys(str(self.known_hosts)).check("[new-server]:2222", self.key))
        self.assertTrue((self.storage / ".syncmysaves/config.yaml").is_file())
        self.assertTrue(yaml.safe_load(common.read_text())["games"])

    def test_ui_and_dry_run_do_not_prompt_or_save_unknown_host(self):
        common = self.profile()
        before = self.known_hosts.read_bytes()
        for option in ("--ui-mode", "--dry-run"):
            with self.subTest(option=option), host_server(self.storage, self.key) as (authentication, create), \
                    patch("sys.argv", ["run", "--config", str(common), option]), \
                    patch("sync_my_saves.setup_logging", return_value=Mock()), \
                    patch("builtins.input") as answer, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(run(), 3)
                answer.assert_not_called()
                create.assert_called_once()
                self.assertEqual(authentication.auth_attempts, 0)
                self.assertEqual(self.known_hosts.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
