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
from core.sftp_upload import PipelinedUpload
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
                    original_write = handle.write
                    handle.write = lambda offset, data: (
                        paramiko.SFTP_FAILURE if self.fail_writes is True or offset in self.fail_writes
                        else original_write(offset, data))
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

    def rmdir(self, path):
        try:
            self.path(path).rmdir()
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


class ReorderedWriteServer(paramiko.SFTPServer):
    """Return paired WRITE replies in reverse order; second reply is an error."""
    def _process(self, command, request, message):
        self.command = command
        super()._process(command, request, message)

    def _send_status(self, request, code, description=None):
        if getattr(self, "command", None) != paramiko.sftp.CMD_WRITE:
            return super()._send_status(request, code, description)
        saved = getattr(self, "saved_status", None)
        if saved is None:
            self.saved_status = (request, code, description)
        else:
            self.saved_status = None
            super()._send_status(request, paramiko.SFTP_FAILURE, "late write failure")
            super()._send_status(*saved)


class CloseFailureServer(paramiko.SFTPServer):
    def _process(self, command, request, message):
        self.command = command
        # These upload regression fixtures fail file CLOSE, not directory
        # CLOSE during the preceding scan (which now correctly fails closed).
        self.file_close = (command == paramiko.sftp.CMD_CLOSE and
                           paramiko.Message(message.get_remainder()).get_binary() not in self.folder_table)
        super()._process(command, request, message)

    def _send_status(self, request, code, description=None):
        if getattr(self, "file_close", False):
            code = paramiko.SFTP_FAILURE
        return super()._send_status(request, code, description)


class InvalidCloseResponseServer(CloseFailureServer):
    def _send_status(self, request, code, description=None):
        if getattr(self, "file_close", False):
            return self._response(request, paramiko.sftp.CMD_DATA, b"invalid close reply")
        return super()._send_status(request, code, description)


class DisconnectingWriteServer(paramiko.SFTPServer):
    def _process(self, command, request, message):
        if command == paramiko.sftp.CMD_WRITE:
            self.writes = getattr(self, "writes", 0) + 1
            if self.writes == 3:
                self.sock.get_transport().close()
                return
        return super()._process(command, request, message)


class SftpWriteTests(unittest.TestCase):
    def test_ssh_disconnect_preserves_original_and_backup_and_retry_replaces_partial_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local, remote = root / "local", root / "remote"
            local.mkdir()
            remote.mkdir()
            content = b"new save" * (128 * 32768 // 8)
            (local / "save.sav").write_bytes(content)
            (remote / "save.sav").write_bytes(b"original")
            os.utime(remote / "save.sav", (1, 1))
            logger = Mock()
            engine = SyncEngine(logger, False, 1, True, True, ".tmp", BackupManager(root / "backups"))
            with sftp_session(remote, server_class=DisconnectingWriteServer) as sftp:
                stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"))
            self.assertEqual((stats.copied, stats.failed), (0, 1))
            self.assertEqual((remote / "save.sav").read_bytes(), b"original")
            self.assertEqual(next((root / "backups").glob("*/game/storage/save.sav")).read_bytes(), b"original")
            logger.warning.assert_called()  # Cleanup cannot reach the disconnected server.
            self.assertTrue((remote / "save.sav.tmp").exists())
            with sftp_session(remote) as sftp:
                stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"))
            self.assertEqual((stats.copied, stats.failed), (1, 0))
            self.assertEqual((remote / "save.sav").read_bytes(), content)
            self.assertFalse((remote / "save.sav.tmp").exists())

    def test_sha256_detects_successfully_acknowledged_corrupt_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local, remote = root / "local", root / "remote"
            local.mkdir()
            remote.mkdir()
            (local / "save.sav").write_bytes(b"new!" * 100000)
            (remote / "save.sav").write_bytes(b"original")
            os.utime(remote / "save.sav", (1, 1))
            original_open = FilesystemServer.open

            def corrupt_open(server, path, flags, attr):
                handle = original_open(server, path, flags, attr)
                if isinstance(handle, paramiko.SFTPHandle) and flags & os.O_WRONLY:
                    write = handle.write
                    handle.write = lambda offset, data: write(offset, b"!" + data[1:])
                return handle

            with sftp_session(remote) as sftp, patch.object(FilesystemServer, "open", corrupt_open):
                engine = SyncEngine(Mock(), False, 1, True, True, ".tmp", BackupManager(root / "backups"))
                stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"))
            self.assertEqual((stats.copied, stats.failed), (0, 1))
            self.assertEqual((remote / "save.sav").read_bytes(), b"original")
            self.assertFalse((remote / "save.sav.tmp").exists())

    def test_mtime_failure_before_publication_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local, remote = root / "local", root / "remote"
            local.mkdir()
            remote.mkdir()
            (local / "save.sav").write_bytes(b"new save")
            (remote / "save.sav").write_bytes(b"original")
            os.utime(remote / "save.sav", (1, 1))
            with sftp_session(remote) as sftp, patch.object(sftp, "utime", side_effect=IOError("mtime failed")), \
                    patch.object(sftp, "posix_rename", side_effect=AssertionError("must not publish")):
                engine = SyncEngine(Mock(), False, 1, True, False, ".tmp", BackupManager(root / "backups"))
                stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"))
            self.assertEqual((stats.copied, stats.failed), (0, 1))
            self.assertEqual((remote / "save.sav").read_bytes(), b"original")
            self.assertFalse((remote / "save.sav.tmp").exists())

    def test_common_config_upload_and_download_on_real_sftp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            local = root / "config.yaml"
            local.write_bytes(b"games: {uploaded: {}}\n")
            with sftp_session(remote) as sftp:
                transport = SftpTransport(sftp, "/")
                self.assertEqual(sync_common_config(local, transport, "config.yaml", 1, False, Mock()), "upload")
                self.assertEqual((remote / "config.yaml").read_bytes(), local.read_bytes())
                (remote / "config.yaml").write_bytes(b"games: {downloaded: {}}\n")
                os.utime(local, (1, 1))
                self.assertEqual(sync_common_config(local, transport, "config.yaml", 1, False, Mock()), "download")
                self.assertEqual(local.read_bytes(), b"games: {downloaded: {}}\n")
            self.assertFalse((remote / "config.yaml.syncmysaves.tmp").exists())
            self.assertFalse((root / "config.yaml.syncmysaves.tmp").exists())

    def test_rolling_pipeline_does_not_drain_entire_batch_during_write(self):
        with tempfile.TemporaryDirectory() as tmp, sftp_session(Path(tmp)) as sftp:
            with SftpTransport(sftp, "/").open_write("save.bin") as dst:
                counts = []
                original = sftp._read_response

                def read(*args, **kwargs):
                    counts.append(len(dst.pending))
                    return original(*args, **kwargs)

                with patch.object(sftp, "_read_response", side_effect=read):
                    dst.write(b"x" * (8 * 1024**2))
                self.assertTrue(counts)
                self.assertEqual(set(counts), {PipelinedUpload.MAX_PENDING})
            self.assertFalse(dst.pending)

    def test_late_reordered_and_close_errors_preserve_destination(self):
        cases = ((paramiko.SFTPServer, {7 * 32768}),
                 (ReorderedWriteServer, False), (CloseFailureServer, False),
                 (InvalidCloseResponseServer, False))
        for server_class, failure in cases:
            for verify in (False, True):
                with self.subTest(server=server_class.__name__, verify=verify), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    local, remote = root / "local", root / "remote"
                    local.mkdir()
                    remote.mkdir()
                    (local / "save.sav").write_bytes(b"new!" * (8 * 32768 // 4))
                    (remote / "save.sav").write_bytes(b"original")
                    os.utime(remote / "save.sav", (1, 1))
                    with sftp_session(remote, fail_writes=failure, server_class=server_class) as sftp:
                        transport = SftpTransport(sftp, "/")
                        engine = SyncEngine(Mock(), False, 1, verify, False, ".tmp", BackupManager(root / "backups"))
                        stats = engine.sync_game("game", "Game", LocalTransport(local), transport)
                        self.assertEqual((stats.copied, stats.failed), (0, 1))
                        self.assertEqual(transport.file_info("save.sav").size, 8)
                    self.assertEqual((remote / "save.sav").read_bytes(), b"original")
                    self.assertEqual(list(remote.iterdir()), [remote / "save.sav"])

    def test_failed_atomic_rename_does_not_remove_original(self):
        for error in (PermissionError("denied"), IOError("unsupported")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                local, remote = root / "local", root / "remote"
                local.mkdir()
                remote.mkdir()
                (local / "save.sav").write_bytes(b"new content")
                (remote / "save.sav").write_bytes(b"original")
                os.utime(remote / "save.sav", (1, 1))
                with sftp_session(remote) as sftp, patch.object(sftp, "posix_rename", side_effect=error), \
                        patch.object(sftp, "rename", side_effect=AssertionError("unsafe fallback")):
                    engine = SyncEngine(Mock(), False, 1, True, True, ".tmp", BackupManager(root / "backups"))
                    stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"))
                self.assertEqual((stats.copied, stats.failed), (0, 1))
                self.assertEqual((remote / "save.sav").read_bytes(), b"original")
                self.assertFalse((remote / "save.sav.tmp").exists())
                self.assertEqual(next((root / "backups").glob("*/game/storage/save.sav")).read_bytes(), b"original")

    def test_verified_upload_and_download_with_backup_on_real_sftp(self):
        for download, device in ((False, "Windows"), (True, "SteamOS")):
            with self.subTest(download=download, device=device), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                local, remote = root / "local", root / "remote"
                local.mkdir()
                remote.mkdir()
                source, destination = (remote, local) if download else (local, remote)
                content = os.urandom(5 * 1024**2 + 17)
                (source / "save.sav").write_bytes(content)
                (destination / "save.sav").write_bytes(b"original")
                os.utime(destination / "save.sav", (1, 1))
                with sftp_session(remote) as sftp:
                    engine = SyncEngine(Mock(), False, 1, True, True, ".tmp", BackupManager(root / "backups"))
                    stats = engine.sync_game("game", "Game", LocalTransport(local), SftpTransport(sftp, "/"),
                                             left_name=device)
                self.assertEqual((stats.copied, stats.failed), (1, 0))
                self.assertEqual((destination / "save.sav").read_bytes(), content)
                self.assertFalse((destination / "save.sav.tmp").exists())
                self.assertEqual(next((root / "backups").glob("*/game/*/save.sav")).read_bytes(), b"original")

    def test_source_read_failure_drains_replies_and_closes_handle(self):
        with tempfile.TemporaryDirectory() as tmp, sftp_session(Path(tmp)) as sftp:
            transport = SftpTransport(sftp, "/")
            with self.assertRaisesRegex(IOError, "source failed"):
                with transport.open_write("partial.bin") as dst:
                    dst.write(b"x" * 65536)
                    raise IOError("source failed")
            self.assertTrue(dst.closed)
            self.assertFalse(dst.pending)
            transport.remove("partial.bin")
            with transport.open_write("next.bin") as dst:
                dst.write(b"next")
            self.assertEqual((Path(tmp) / "next.bin").read_bytes(), b"next")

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
                with patch("core.sftp_client.paramiko.SSHClient", return_value=ssh), \
                        patch("core.sftp_client.sys", platform="linux"):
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
                        pending_counts.append(len(dst.pending))
                        return read_response(*args, **kwargs)

                    with patch.object(sftp, "_read_response", side_effect=observe_response):
                        dst.write(content)
                    self.assertGreater(max(pending_counts, default=len(dst.pending)), 1)
                    self.assertLessEqual(max(pending_counts, default=0), PipelinedUpload.MAX_PENDING)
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
            self.assertFalse((remote / "config.yaml.syncmysaves.tmp").exists())
