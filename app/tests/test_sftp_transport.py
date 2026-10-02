from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from core.backup import BackupManager
from core.config_sync import sync_common_config
from core.local_transport import LocalTransport
from core.sftp_client import connect_sftp
from core.sftp_transport import SftpTransport
from core.sync_engine import SyncEngine


class TestSSHServer(paramiko.ServerInterface):
    def check_auth_none(self, username):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, channel_id):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class FilesystemServer(paramiko.SFTPServerInterface):
    def __init__(self, server, root, fail_writes=False):
        super().__init__(server)
        self.root = root
        self.fail_writes = fail_writes

    def path(self, path):
        return self.root / path.lstrip("/")

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.path(path).stat())
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def list_folder(self, path):
        try:
            result = []
            for child in self.path(path).iterdir():
                entry = paramiko.SFTPAttributes.from_stat(child.stat())
                entry.filename = child.name
                result.append(entry)
            return result
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def open(self, path, flags, attr):
        try:
            file = os.fdopen(os.open(self.path(path), flags, 0o600), "wb" if flags & os.O_WRONLY else "rb")
            handle = paramiko.SFTPHandle(flags)
            if flags & os.O_WRONLY:
                handle.writefile = file
                if self.fail_writes:
                    handle.write = lambda offset, data: paramiko.SFTP_FAILURE
            else:
                handle.readfile = file
            return handle
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def mkdir(self, path, attr):
        try:
            self.path(path).mkdir()
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def remove(self, path):
        try:
            self.path(path).unlink()
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def posix_rename(self, oldpath, newpath):
        self.path(oldpath).replace(self.path(newpath))
        return paramiko.SFTP_OK

    def chattr(self, path, attr):
        paramiko.SFTPServer.set_file_attr(str(self.path(path)), attr)
        return paramiko.SFTP_OK


@contextmanager
def sftp_session(root, fail_writes=False, server_class=paramiko.SFTPServer):
    client_socket, server_socket = socket.socketpair()
    server = paramiko.Transport(server_socket)
    client = paramiko.Transport(client_socket)
    try:
        server.add_server_key(paramiko.RSAKey.generate(1024))
        server.set_subsystem_handler("sftp", server_class, FilesystemServer,
                                     root=root, fail_writes=fail_writes)
        thread = threading.Thread(target=server.start_server, kwargs={"server": TestSSHServer()}, daemon=True)
        thread.start()
        client.start_client(timeout=5)
        client.auth_none("test")
        thread.join(timeout=5)
        with paramiko.SFTPClient.from_transport(client) as sftp:
            sftp.get_channel().settimeout(5)
            yield sftp
    finally:
        client.close()
        server.close()


class SftpWriteTests(unittest.TestCase):
    def test_scan_progress_updates_before_large_remote_listing_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nested/empty").mkdir(parents=True)
            for index in range(60):
                (root / f"save-{index}.sav").write_bytes(b"save")
            events = []
            with sftp_session(root) as sftp:
                original_list = sftp.listdir_iter

                def slow_list(path, **kwargs):
                    for index, entry in enumerate(original_list(path, **kwargs)):
                        if path == "/" and index == 20:
                            time.sleep(0.26)
                        yield entry

                with patch.object(sftp, "listdir_iter", side_effect=slow_list):
                    files = SftpTransport(sftp, "/").scan_with_progress(events.append)
            self.assertEqual(len(files), 60)
            self.assertTrue(any(0 < event["scan_files_found"] < 60 and not event["scan_complete"]
                                for event in events))
            self.assertTrue(any(event["scan_path"] == "nested/empty" for event in events))
            final = events[-1]
            self.assertTrue(final["scan_complete"])
            self.assertEqual(final["scan_files_found"], 60)
            self.assertEqual((final["scan_directories_done"], final["scan_directories_found"]), (3, 3))

    def test_connection_opens_working_sftp_channel_with_larger_receive_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "save.sav").write_bytes(b"save")
            with sftp_session(root) as existing:
                ssh = Mock()
                ssh.get_transport.return_value = existing.get_channel().get_transport()
                with patch("core.sftp_client.paramiko.SSHClient", return_value=ssh):
                    client, sftp = connect_sftp({"auth": {"type": "password", "password": "test"}}, Mock())
                try:
                    self.assertIs(client, ssh)
                    self.assertEqual(sftp.get_channel().in_window_size, 8 * 1024 * 1024)
                    self.assertEqual(SftpTransport(sftp, "/").file_info("save.sav").size, 4)
                finally:
                    sftp.close()

    def test_scan_reads_multiple_pages_and_reuses_existing_parent_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "nested"
            nested.mkdir()
            for index in range(180):
                (root / f"save-{index}.sav").write_bytes(b"save")
            (nested / "Иван.sav").write_bytes(b"nested")
            with sftp_session(root) as sftp:
                transport = SftpTransport(sftp, "/")
                files = transport.scan()
                self.assertEqual(len(files), 181)
                self.assertEqual(files["nested/Иван.sav"].size, 6)
                self.assertEqual(transport.file_info("nested/Иван.sav"), files["nested/Иван.sav"])
                self.assertIsNone(transport.file_info("missing.sav"))
                self.assertIsNone(transport.file_info("nested"))
                with patch.object(sftp, "mkdir", wraps=sftp.mkdir) as mkdir:
                    for index in range(3):
                        with transport.open_write(f"nested/new-{index}.sav") as file:
                            file.write(b"new")
                    mkdir.assert_not_called()
                    with transport.open_write("created/subdir/save.sav") as file:
                        file.write(b"new")
                    self.assertEqual(mkdir.call_count, 2)
                    with transport.open_write("created/subdir/another.sav") as file:
                        file.write(b"new")
                    self.assertEqual(mkdir.call_count, 2)
                self.assertEqual(len(transport.scan()), 186)

    def test_failed_mkdir_does_not_poison_directory_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with sftp_session(root) as sftp:
                transport = SftpTransport(sftp, "/")
                with patch.object(sftp, "mkdir", side_effect=PermissionError("denied")):
                    with self.assertRaises(FileNotFoundError):
                        transport.make_parent_dirs("created/save.sav")
                self.assertNotIn("/created", transport._directories)
                with transport.open_write("created/save.sav") as file:
                    file.write(b"new")
                self.assertEqual((root / "created/save.sav").read_bytes(), b"new")

    def test_upload_pipelines_requests_and_preserves_complete_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = b"save data\x00" * 200000
            with sftp_session(root) as sftp:
                pending_counts = []
                with SftpTransport(sftp, "/").open_write("save.bin") as dst:
                    read_response = sftp._read_response

                    def observe_response(*args, **kwargs):
                        pending_counts.append(len(dst._reqs))
                        return read_response(*args, **kwargs)

                    with patch.object(sftp, "_read_response", side_effect=observe_response):
                        dst.write(content)
                    self.assertGreater(max(pending_counts, default=len(dst._reqs)), 1)
                self.assertTrue(dst.closed)
                self.assertEqual((root / "save.bin").read_bytes(), content)

    def test_deferred_write_failure_preserves_save_and_removes_temporary_file(self):
        for verify in (False, True):
            with self.subTest(verify=verify), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                local, remote = root / "local", root / "remote"
                local.mkdir()
                remote.mkdir()
                (local / "save.sav").write_bytes(b"new save")
                (remote / "save.sav").write_bytes(b"old")
                os.utime(remote / "save.sav", (1000, 1000))
                with sftp_session(remote, fail_writes=True) as sftp:
                    engine = SyncEngine(Mock(), False, 1, verify, False, ".tmp", BackupManager(root / "backups"))
                    stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"))
                self.assertEqual(stats.failed, 1)
                self.assertEqual(stats.copied, 0)
                self.assertEqual((remote / "save.sav").read_bytes(), b"old")
                self.assertFalse((remote / "save.sav.tmp").exists())

    def test_deferred_config_write_failure_preserves_remote_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            config = root / "config.yaml"
            config.write_text("games: {new: {}}\n")
            (remote / "config.yaml").write_text("games: {}\n")
            os.utime(remote / "config.yaml", (1000, 1000))
            with sftp_session(remote, fail_writes=True) as sftp, self.assertRaises(IOError):
                sync_common_config(config, SftpTransport(sftp, "/"), "config.yaml", 1, False, Mock())
            self.assertEqual((remote / "config.yaml").read_text(), "games: {}\n")
            self.assertFalse((remote / "config.yaml.savesync.tmp").exists())
