from __future__ import annotations

import socket
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

import paramiko

from core.errors import TransportError
from core.sftp_client import WINDOWS_SEND_BUFFER_BYTES, connect_sftp


SETTINGS = {"host": "test.invalid", "port": 2222, "username": "test",
            "connect_timeout_seconds": 7, "retry_delay_seconds": 0,
            "auth": {"type": "password", "password": "test-password"}}


@contextmanager
def connection_mocks(platform="win32"):
    sock = Mock()
    sock.getsockopt.return_value = 65536
    client, sftp = Mock(), Mock()
    with patch("core.sftp_client.sys", platform=platform), \
            patch("core.sftp_client.socket.create_connection", return_value=sock) as create, \
            patch("core.sftp_client.paramiko.SSHClient", return_value=client) as clients, \
            patch("core.sftp_client.paramiko.SFTPClient.from_transport", return_value=sftp) as opening:
        yield sock, client, sftp, create, clients, opening


class SftpClientTests(unittest.TestCase):
    def test_windows_socket_is_tuned_before_ssh_and_preserves_auth_and_host_verification(self):
        with patch("core.sftp_client.Path.is_file", return_value=False), \
                connection_mocks() as (sock, client, sftp, create, _, opening):
            def connected(**kwargs):
                sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_SNDBUF,
                                                       WINDOWS_SEND_BUFFER_BYTES)
                self.assertIs(kwargs["sock"], sock)
                self.assertEqual(kwargs["password"], "test-password")
                self.assertEqual(kwargs["username"], "test")
                self.assertEqual(kwargs["timeout"], 7)
                self.assertEqual(kwargs["banner_timeout"], 7)
                self.assertEqual(kwargs["auth_timeout"], 7)
                self.assertFalse(kwargs["look_for_keys"])
                self.assertFalse(kwargs["allow_agent"])

            client.connect.side_effect = connected
            self.assertEqual(connect_sftp(SETTINGS, Mock()), (client, sftp))
            create.assert_called_once_with(("test.invalid", 2222), timeout=7)
            client.load_system_host_keys.assert_called_once()
            self.assertIsInstance(client.set_missing_host_key_policy.call_args.args[0], paramiko.RejectPolicy)
            opening.assert_called_once_with(client.get_transport.return_value, window_size=8 * 1024**2)
            sock.close.assert_not_called()

    def test_windows_does_not_reduce_a_larger_send_buffer_and_preserves_key_auth(self):
        with connection_mocks() as (sock, client, sftp, _, _, _):
            sock.getsockopt.return_value = 2 * WINDOWS_SEND_BUFFER_BYTES
            settings = {**SETTINGS, "auth": {"type": "key", "key_file": "test-key",
                                            "passphrase": "test-passphrase"}}
            self.assertEqual(connect_sftp(settings, Mock()), (client, sftp))
            sock.setsockopt.assert_not_called()
            self.assertEqual(client.connect.call_args.kwargs["key_filename"], "test-key")
            self.assertEqual(client.connect.call_args.kwargs["passphrase"], "test-passphrase")
            self.assertNotIn("password", client.connect.call_args.kwargs)

    def test_linux_keeps_paramiko_socket_creation(self):
        for platform in ("linux",):
            with self.subTest(platform=platform), connection_mocks(platform) as (sock, client, sftp, create, _, _):
                self.assertEqual(connect_sftp(SETTINGS, Mock()), (client, sftp))
                create.assert_not_called()
                sock.setsockopt.assert_not_called()
                self.assertNotIn("sock", client.connect.call_args.kwargs)

    def test_socket_tuning_failure_does_not_break_the_connection(self):
        for method in ("setsockopt", "getsockopt"):
            with self.subTest(method=method), connection_mocks() as (sock, client, sftp, _, _, _):
                getattr(sock, method).side_effect = OSError("unsupported option")
                logger = Mock()
                self.assertEqual(connect_sftp(SETTINGS, logger), (client, sftp))
                self.assertIs(client.connect.call_args.kwargs["sock"], sock)
                logger.warning.assert_called_once()
                self.assertNotIn("test-password", str(logger.warning.call_args))
                sock.close.assert_not_called()

    def test_failed_authentication_closes_socket_and_retry_gets_fresh_socket(self):
        with connection_mocks() as (first_socket, first_client, sftp, create, clients, _):
            second_socket, second_client = Mock(), Mock()
            second_socket.getsockopt.return_value = 65536
            create.side_effect = (first_socket, second_socket)
            clients.side_effect = (first_client, second_client)
            first_client.connect.side_effect = paramiko.AuthenticationException("test failure")
            self.assertEqual(connect_sftp({**SETTINGS, "retries": 2}, Mock()), (second_client, sftp))
            first_client.close.assert_called_once()
            first_socket.close.assert_called_once()
            second_socket.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_SNDBUF,
                                                            WINDOWS_SEND_BUFFER_BYTES)
            second_socket.close.assert_not_called()
            self.assertIs(second_client.connect.call_args.kwargs["sock"], second_socket)

    def test_connection_and_channel_failure_release_resources(self):
        for stage in ("tcp", "ssh", "sftp"):
            with self.subTest(stage=stage), connection_mocks() as (sock, client, _, create, _, opening):
                if stage == "tcp":
                    create.side_effect = OSError("test failure")
                elif stage == "ssh":
                    client.connect.side_effect = paramiko.BadHostKeyException("test.invalid", Mock(), Mock())
                else:
                    opening.side_effect = paramiko.SSHException("test failure")
                with self.assertRaises(TransportError):
                    connect_sftp({**SETTINGS, "retries": 1}, Mock())
                client.close.assert_called_once()
                self.assertEqual(sock.close.call_count, 0 if stage == "tcp" else 1)

    def test_cancellation_closes_the_unclaimed_socket_without_retry(self):
        with connection_mocks() as (sock, client, _, create, _, _):
            client.connect.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                connect_sftp(SETTINGS, Mock())
            client.close.assert_called_once()
            sock.close.assert_called_once()
            create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
