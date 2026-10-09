from __future__ import annotations

import stat
import tempfile
import threading
import time
import unittest
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import paramiko

from benchmark_sftp_scan import benchmark, main as benchmark_main, synthetic_tree
from core.backup import BackupManager
from core.errors import TransportError
from core.local_transport import LocalTransport
from core.normalized_transport import NormalizedTransport
from core.sftp_transport import SftpTransport
from core.sync_engine import SyncEngine
from test_sftp_transport import FilesystemServer, sftp_session


class ControlledClient:
    def __init__(self, tree, delay=0.002, errors=None):
        self.tree, self.delay = tree, delay
        self.errors = errors or {}
        self.closed = threading.Event()
        self.busy = threading.Lock()
        self.calls = []

    def listdir_attr(self, path):
        if not self.busy.acquire(blocking=False):
            raise AssertionError("Concurrent requests on one SFTPClient")
        try:
            self.calls.append(path)
            if self.closed.wait(self.delay):
                raise EOFError("closed")
            if path in self.errors:
                raise self.errors[path]
            return self.tree[path]
        finally:
            self.busy.release()

    def close(self):
        self.closed.set()


class ControlledTransport(SftpTransport):
    def __init__(self, tree, channels=4, delay=0.002, errors=None, timeout=30):
        super().__init__(ControlledClient(tree, delay, errors), "/", channels, timeout)
        self.clients = [self.sftp]

    def _open_scan_client(self):
        client = ControlledClient(self.sftp.tree, self.sftp.delay, self.sftp.errors)
        self.clients.append(client)
        return client


class ParallelScanTests(unittest.TestCase):
    def assert_no_scan_threads(self):
        self.assertFalse([t.name for t in threading.enumerate() if t.name.startswith("sftp-scan")])

    def test_complete_metadata_empty_unicode_and_symlinks_match(self):
        tree = synthetic_tree()
        tree["/"].append(SimpleNamespace(filename="empty", st_mode=stat.S_IFDIR))
        tree["/empty"] = []
        tree["/"].append(SimpleNamespace(filename="loop", st_mode=stat.S_IFLNK))
        name = unicodedata.normalize("NFD", "é файл.sav")
        tree["/"].append(SimpleNamespace(filename=name, st_mode=stat.S_IFREG, st_size=17, st_mtime=123.0))
        sequential = ControlledTransport(tree, 1)
        expected = sequential.scan()
        for channels in (2, 4, 8):
            with self.subTest(channels=channels):
                transport = ControlledTransport(tree, channels)
                self.assertEqual(transport.scan(), expected)
                self.assertEqual(transport.last_scan_directories, sequential.last_scan_directories)
                calls = [path for c in transport.clients for path in c.calls]
                self.assertEqual(len(calls), len(set(calls)))
                self.assertEqual(len(calls), 121)
                self.assertNotIn("/loop", calls)
                self.assertTrue(all(c.closed.is_set() for c in transport.clients[1:]))
                self.assertFalse(transport.sftp.closed.is_set())
                self.assert_no_scan_threads()

    def test_progress_is_serialized_monotonic_complete_and_throttled(self):
        events, callback_threads = [], []
        main_thread = threading.get_ident()
        transport = ControlledTransport(synthetic_tree(), 8)

        def report(event):
            events.append(event)
            callback_threads.append(threading.get_ident())

        files = transport.scan_with_progress(report)
        self.assertEqual(set(callback_threads), {main_thread})
        self.assertLess(len(events), 10)
        for field in ("scan_files_found", "scan_directories_done", "scan_directories_found"):
            self.assertEqual([e[field] for e in events], sorted(e[field] for e in events))
        self.assertTrue(all(e["scan_directories_found"] >= e["scan_directories_done"] for e in events))
        self.assertFalse(any(e["scan_complete"] for e in events[:-1]))
        self.assertEqual((events[-1]["scan_directories_found"], events[-1]["scan_directories_done"]), (120, 120))
        self.assertEqual(events[-1]["scan_files_found"], len(files))
        self.assertTrue(events[-1]["scan_complete"])

    def test_empty_queue_waits_for_inflight_children(self):
        tree = {"/": [SimpleNamespace(filename="child", st_mode=stat.S_IFDIR)],
                "/child": [SimpleNamespace(filename="grandchild", st_mode=stat.S_IFDIR)],
                "/child/grandchild": []}
        transport = ControlledTransport(tree, 8, delay=0.01)
        self.assertEqual(transport.scan(), {})
        self.assertEqual(transport.last_scan_directories, {"", "child", "child/grandchild"})
        self.assert_no_scan_threads()

    def test_errors_never_return_partial_snapshot_and_close_all_clients(self):
        path = next(path for path in synthetic_tree() if path != "/")
        for channels in (1, 2, 4, 8):
            for error in (FileNotFoundError("gone"), PermissionError("denied"),
                          TimeoutError("timeout"), EOFError("closed"), paramiko.SSHException("network")):
                with self.subTest(channels=channels, error=type(error).__name__):
                    events = []
                    transport = ControlledTransport(synthetic_tree(), channels, errors={path: error})
                    with self.assertRaises(TransportError):
                        transport.scan_with_progress(events.append)
                    self.assertTrue(events[-1]["scan_error"])
                    self.assertFalse(any(e["scan_complete"] for e in events))
                    self.assertEqual(transport.last_scan_directories, set())
                    self.assertEqual(transport._directories, set())
                    self.assertTrue(all(c.closed.is_set() for c in transport.clients))
                    self.assert_no_scan_threads()

    def test_timeout_and_cancellation_interrupt_workers(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                transport = ControlledTransport(synthetic_tree(), 4, delay=10, timeout=0.1 if not cancel else 30)
                cancellation = threading.Event()
                timer = threading.Timer(0.05, cancellation.set)
                if cancel:
                    timer.start()
                started = time.monotonic()
                try:
                    with self.assertRaises(TransportError):
                        transport.scan(cancel_event=cancellation)
                finally:
                    timer.cancel()
                    if timer.ident is not None:
                        timer.join()
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(all(c.closed.is_set() for c in transport.clients))
                self.assert_no_scan_threads()

    def test_callback_cancellation_and_partial_channel_startup_cleanup(self):
        transport = ControlledTransport(synthetic_tree())
        opened = ControlledClient({})
        with patch.object(transport, "_open_scan_client", side_effect=[opened, PermissionError("limit")]):
            with self.assertRaises(TransportError):
                transport.scan()
        self.assertTrue(transport.sftp.closed.is_set())
        self.assertTrue(opened.closed.is_set())
        transport = ControlledTransport(synthetic_tree())

        def cancel(event):
            if event["scan_directories_done"]:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            transport.scan_with_progress(cancel)
        self.assertTrue(all(c.closed.is_set() for c in transport.clients))
        self.assert_no_scan_threads()

    def test_latency_benefit_without_external_vps(self):
        times = []
        for channels in (1, 4):
            transport = ControlledTransport(synthetic_tree(), channels, delay=0.01)
            started = time.perf_counter()
            files = transport.scan()
            times.append(time.perf_counter() - started)
            self.assertEqual(len(files), 204)
        self.assertLess(times[1], times[0] * 0.6)

    def test_incomplete_scan_never_plans_copy_delete_backup_or_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "save.sav").write_bytes(b"precious")
            for channels in (1, 4):
                transport = ControlledTransport(synthetic_tree(), channels, errors={"/": PermissionError("denied")})
                with patch("core.sync_engine.build_plan") as plan, \
                        patch("core.sync_engine.sha256_file") as digest, \
                        patch.object(transport, "remove", create=True) as remove:
                    engine = SyncEngine(Mock(), False, 1, True, True, ".tmp", BackupManager(root / "backup"))
                    stats = engine.sync_game("game", "Game", LocalTransport(root), transport,
                                             previous_paths={"save.sav"}, delete_missing_files=True)
                self.assertEqual(stats.failed, 1)
                self.assertIsNone(stats.final_paths)
                plan.assert_not_called()
                digest.assert_not_called()
                remove.assert_not_called()
                self.assertFalse((root / "backup").exists())
                self.assertEqual((root / "save.sav").read_bytes(), b"precious")

    def test_final_scan_failure_does_not_save_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left, right = root / "left", root / "right"
            left.mkdir()
            right.mkdir()
            (left / "save.sav").write_bytes(b"save")
            remote = LocalTransport(right)
            original = remote.scan_with_progress
            calls = []

            def scan(*args, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    raise PermissionError("final scan failed")
                return original(*args, **kwargs)

            with patch.object(remote, "scan_with_progress", side_effect=scan):
                stats = SyncEngine(Mock(), False, 1, True, True, ".tmp", BackupManager(root / "backup")).sync_game(
                    "game", "Game", LocalTransport(left), remote)
            self.assertEqual((stats.copied, stats.failed), (1, 1))
            self.assertIsNone(stats.final_paths)
            self.assertEqual((right / "save.sav").read_bytes(), b"save")

    def test_engine_error_progress_preserves_monotonic_counts(self):
        events = []
        tree = synthetic_tree()
        path = next(p for p in tree if p != "/")
        with tempfile.TemporaryDirectory() as tmp:
            engine = SyncEngine(Mock(), False, 1, True, True, ".tmp", BackupManager(Path(tmp)), events.append)
            remote = NormalizedTransport(ControlledTransport(tree, errors={path: PermissionError("denied")}),
                                         ".tmp", "remote")
            with self.assertRaises(TransportError):
                engine._scan(remote, "Game", "remote", 2)
        self.assertTrue(events[-1]["scan_error"])
        for field in ("scan_files_found", "scan_directories_done", "scan_directories_found"):
            self.assertEqual([e[field] for e in events], sorted(e[field] for e in events))
        self.assertFalse(any(e["scan_complete"] for e in events))

    def test_unicode_conflicts_still_abort_parallel_normalization(self):
        tree = {"/": [SimpleNamespace(filename=n, st_mode=stat.S_IFREG, st_size=s, st_mtime=1)
                       for n, s in (("é.sav", 1), (unicodedata.normalize("NFD", "é.sav"), 2))]}
        events = []
        with self.assertRaises(TransportError):
            NormalizedTransport(ControlledTransport(tree), ".tmp", "remote").scan(progress_callback=events.append)
        self.assertFalse(any(e["scan_complete"] for e in events))

    def test_benchmark_checks_metadata_not_just_counts_and_does_no_writes(self):
        output = []
        tree = {"/": [SimpleNamespace(filename="save", st_mode=stat.S_IFREG, st_size=1, st_mtime=1)]}

        def factory(channels):
            variant = {"/": [SimpleNamespace(filename="save", st_mode=stat.S_IFREG, st_size=channels, st_mtime=1)]}
            return ControlledTransport(tree if channels == 1 else variant, channels, delay=0)

        self.assertEqual(benchmark(factory, 2, output.append), 1)
        self.assertTrue(any("metadata_match=False" in line for line in output))
        self.assertIn("No recommendation", output[-1])

    def test_real_channels_use_same_ssh_close_extras_and_preserve_primary_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Игрок/empty").mkdir(parents=True)
            (root / "Игрок/save.sav").write_bytes(b"save")
            with sftp_session(root) as sftp:
                expected = SftpTransport(sftp, "/").scan()
                for count in (2, 4, 8):
                    transport = SftpTransport(sftp, "/", count)
                    channels = []
                    original = transport._open_scan_client

                    def open_client():
                        client = original()
                        channels.append(client.get_channel())
                        return client

                    with patch.object(transport, "_open_scan_client", side_effect=open_client):
                        self.assertEqual(transport.scan(), expected)
                    self.assertEqual(len(channels), count - 1)
                    self.assertTrue(all(c.get_transport() is sftp.get_channel().get_transport() for c in channels))
                    self.assertTrue(all(c.closed for c in channels))
                    self.assertFalse(sftp.get_channel().closed)
                    self.assertEqual(sftp.get_channel().gettimeout(), 5)
                    with transport.open_write("Игрок/new.sav") as file:
                        file.write(b"new")
                    with transport.open_read("Игрок/new.sav") as file:
                        self.assertEqual(file.read(), b"new")
                    transport.remove("Игрок/new.sav")
                    self.assert_no_scan_threads()

    def test_real_listing_timeout_closes_channels_and_threads(self):
        original = FilesystemServer.list_folder

        def slow(server, path):
            time.sleep(0.3)
            return original(server, path)

        for count in (1, 4):
            with tempfile.TemporaryDirectory() as tmp, sftp_session(Path(tmp)) as sftp:
                transport = SftpTransport(sftp, "/", count, scan_timeout=0.1)
                with patch.object(FilesystemServer, "list_folder", slow):
                    with self.assertRaises(TransportError):
                        transport.scan()
                self.assertTrue(sftp.get_channel().closed)
                self.assert_no_scan_threads()

    def test_subsystem_handshake_timeout_closes_channel_and_watchdog(self):
        closed = threading.Event()
        channel = Mock()
        channel.close.side_effect = closed.set

        def stalled_subsystem(name):
            if closed.wait(1):
                raise EOFError("channel closed during handshake")
            raise AssertionError("handshake timeout did not interrupt")

        channel.invoke_subsystem.side_effect = stalled_subsystem
        primary = Mock()
        primary.get_channel.return_value.get_transport.return_value.open_session.return_value = channel
        transport = SftpTransport(primary, "/", 4, scan_timeout=0.05)
        with self.assertRaises(EOFError):
            transport._open_scan_client()
        self.assertTrue(closed.is_set())
        self.assert_no_scan_threads()

    def test_real_directory_close_error_is_scan_failure(self):
        class DirectoryCloseFailure(paramiko.SFTPServer):
            def _process(self, command, request, message):
                directory_close = (command == paramiko.sftp.CMD_CLOSE and
                                   paramiko.Message(message.get_remainder()).get_binary() in self.folder_table)
                if directory_close:
                    self._send_status(request, paramiko.SFTP_FAILURE, "directory CLOSE failed")
                    return
                return super()._process(command, request, message)

        with tempfile.TemporaryDirectory() as tmp, sftp_session(Path(tmp), server_class=DirectoryCloseFailure) as sftp:
            with self.assertRaises(TransportError):
                SftpTransport(sftp, "/", 4).scan()
            self.assertTrue(sftp.get_channel().closed)
            self.assert_no_scan_threads()

    def test_sequential_mid_listing_failure_closes_generator_watchdog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "save").write_bytes(b"save")
            with sftp_session(root) as sftp:
                transport = SftpTransport(sftp, "/")
                with patch("core.sftp_transport.FileInfo", side_effect=ValueError("invalid metadata")):
                    with self.assertRaises(TransportError) as caught:
                        transport.scan()
                # Retain the exception/traceback: GC must not be needed to
                # close the partially consumed generator and its watchdog.
                self.assertIsNotNone(caught.exception.__cause__)
                self.assertTrue(sftp.get_channel().closed)
                self.assert_no_scan_threads()

    def test_real_benchmark_cli_uses_existing_config_without_mutations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game/nested").mkdir(parents=True)
            (root / "game/nested/save.sav").write_bytes(b"precious")
            config = root / "config.yaml"
            config.write_text("runtime: {platform: windows}\nstorage: {mode: sftp}\n"
                              "paths: {sftp_sync_root: /}\ngames: {game: {windows: unused}}\n")
            original_config = config.read_bytes()
            with sftp_session(root) as sftp, \
                    patch("benchmark_sftp_scan.connect_sftp", return_value=(Mock(), sftp)), \
                    patch("builtins.print") as output:
                self.assertEqual(benchmark_main(["--config", str(config), "--game", "game", "--repeats", "2"]), 0)
            self.assertEqual((root / "game/nested/save.sav").read_bytes(), b"precious")
            self.assertEqual(config.read_bytes(), original_config)
            self.assertTrue(any("metadata_match=True" in call.args[0] for call in output.call_args_list))
            self.assert_no_scan_threads()


if __name__ == "__main__":
    unittest.main()
