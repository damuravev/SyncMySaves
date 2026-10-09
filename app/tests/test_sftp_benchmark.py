from __future__ import annotations

import io
import json
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from benchmark_sftp import DIAGNOSTIC_METHODS, METHODS, main, run_benchmark
from sftp_diagnostics import CallTimes, thread_switch_interval
from test_sftp_transport import sftp_session


class DelayedWriteStatusServer(paramiko.SFTPServer):
    """Controlled 40 ms ACK delay without serializing incoming WRITEs.

    A latency experiment, not a model of VPS bandwidth/CPU/TCP behaviour.
    The worker is the sole sender during WRITE, avoiding packet interleaving.
    """
    ACK_DELAY_SECONDS = 0.04

    def __init__(self, *args, **kwargs):
        self.packet_lock = threading.Lock()
        super().__init__(*args, **kwargs)
        self.statuses = queue.Queue()
        self.command = None
        self.worker = threading.Thread(target=self.send_statuses, daemon=True)
        self.worker.start()

    def send_statuses(self):
        while True:
            item = self.statuses.get()
            if item is None:
                self.statuses.task_done()
                return
            deadline, args = item
            time.sleep(max(0, deadline - time.monotonic()))
            try:
                super()._send_status(*args)
            except (EOFError, OSError):
                return
            finally:
                self.statuses.task_done()

    def _send_packet(self, *args):
        # A large READ response spans several SSH channel sends; guard its
        # entire SFTP frame against the ACK worker's concurrent packet sends.
        with self.packet_lock:
            return super()._send_packet(*args)

    def _process(self, command, request, message):
        if command != paramiko.sftp.CMD_WRITE:
            self.statuses.join()
        self.command = command
        super()._process(command, request, message)

    def _send_status(self, *args):
        if self.command == paramiko.sftp.CMD_WRITE:
            self.statuses.put((time.monotonic() + self.ACK_DELAY_SECONDS, args))
        else:
            super()._send_status(*args)

    def finish_subsystem(self):
        self.statuses.put(None)
        self.worker.join(timeout=2)
        super().finish_subsystem()


class SftpBenchmarkTests(unittest.TestCase):
    def test_diagnostic_suite_traces_packet_fitting_and_restores_methods_and_scheduling(self):
        interval = sys.getswitchinterval()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            source = root / "source.lsv"
            source.write_bytes(b"save data" * 10000)
            before = source.stat().st_mtime_ns
            with sftp_session(remote) as sftp, redirect_stdout(io.StringIO()):
                channel = sftp.get_channel()
                send_function = channel.send.__func__
                window_function = channel._wait_for_send_window.__func__
                packetizer = channel.get_transport().packetizer
                packet_function = packetizer.write_all.__func__
                rows = run_benchmark(sftp, source, "/", methods=DIAGNOSTIC_METHODS,
                                     repeats=1, trace_ssh=True, profile_dir=root)
                self.assertIs(channel.send.__func__, send_function)
                self.assertIs(channel._wait_for_send_window.__func__, window_function)
                self.assertIs(packetizer.write_all.__func__, packet_function)
            self.assertEqual(sys.getswitchinterval(), interval)
            self.assertEqual(source.stat().st_mtime_ns, before)
            self.assertEqual(list(remote.iterdir()), [])
            self.assertEqual(len(list(root.glob("*.pstats"))), 4)
            by_method = {row["method"]: row for row in rows}
            baseline, fitted = by_method["transport"], by_method["transport-fit"]
            self.assertEqual(baseline["write_payload_max_bytes"], 32768)
            self.assertLess(fitted["write_payload_max_bytes"], 32768)
            self.assertGreater(baseline["ssh_trace"]["channel_send"]["calls"],
                               fitted["ssh_trace"]["channel_send"]["calls"])
            for row in rows:
                self.assertTrue(row["sha256_ok"])
                self.assertGreater(row["source_read_seconds"], 0)
                self.assertEqual(row["thread_switch_seconds"], 0.001 if row["method"].endswith("-switch") else interval)
                trace = row["ssh_trace"]
                self.assertEqual(trace["window_empty_calls"], 0)
                for layer in ("channel_send", "channel_window", "transport_send", "packet_send", "socket_write_all"):
                    self.assertGreater(trace[layer]["seconds"], 0)
                    self.assertEqual(sum(trace[layer]["histogram"].values()), trace[layer]["calls"])

    def test_diagnostic_upload_failure_restores_probes_interval_and_cleans_storage(self):
        interval = sys.getswitchinterval()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.lsv"
            source.write_bytes(b"save" * 10000)
            remote = root / "remote"
            remote.mkdir()
            with sftp_session(remote, fail_writes=True) as sftp:
                channel = sftp.get_channel()
                send_function = channel.send.__func__
                with self.assertRaises(IOError):
                    run_benchmark(sftp, source, "/", methods=("transport-fit-switch",), trace_ssh=True)
                self.assertIs(channel.send.__func__, send_function)
                self.assertEqual(sys.getswitchinterval(), interval)
                self.assertEqual(sftp.listdir("/"), [])

    def test_main_saves_completed_rows_and_profiles_without_live_network_or_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            source = root / "source.lsv"
            source.write_bytes(b"save" * 10000)
            output = root / "report.json"
            argv = ["benchmark_sftp.py", "--file", str(source), "--host", "unused.test",
                    "--username", "test", "--remote-dir", "/", "--repeats", "1",
                    "--diagnostic-suite", "--send-buffer-kib", "1024",
                    "--profile-dir", str(root / "profiles"), "--output", str(output)]
            with sftp_session(remote) as sftp, patch("sys.argv", argv), \
                    patch("benchmark_sftp.socket.create_connection", return_value=Mock(getsockopt=Mock(return_value=65536))) as connect, \
                    patch("benchmark_sftp.paramiko.SSHClient", return_value=Mock()) as ssh_factory, \
                    redirect_stdout(io.StringIO()):
                ssh_factory.return_value.get_transport.return_value = sftp.get_channel().get_transport()
                self.assertEqual(main(), 0)
                connect.return_value.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024**2)
            report = json.loads(output.read_text())
            self.assertEqual(report["status"], "completed")
            self.assertEqual(len(report["results"]), 4)
            self.assertEqual(report["environment"]["socket_send_buffer_requested_bytes"], 1024**2)
            self.assertEqual(report["environment"]["socket_send_buffer_actual_bytes"], 65536)
            self.assertEqual(len(list((root / "profiles").glob("run-*/*.pstats"))), 4)
            self.assertEqual(list(remote.iterdir()), [])
            self.assertNotIn("password", output.read_text())

    def test_main_preserves_partial_results_and_does_not_print_exception_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            source = root / "source.lsv"
            source.write_bytes(b"save")
            output = root / "report.json"
            argv = ["benchmark_sftp.py", "--file", str(source), "--host", "unused.test",
                    "--username", "test", "--remote-dir", "/", "--output", str(output)]

            def interrupted(*args, on_result, **kwargs):
                on_result({"method": "transport", "sha256_ok": True})
                self.assertEqual(json.loads(output.read_text())["status"], "running")
                raise IOError("sensitive server supplied text")

            with sftp_session(remote) as sftp, patch("sys.argv", argv), \
                    patch("benchmark_sftp.socket.create_connection", return_value=Mock(getsockopt=Mock(return_value=65536))) as connect, \
                    patch("benchmark_sftp.paramiko.SSHClient", return_value=Mock()) as ssh_factory, \
                    patch("benchmark_sftp.run_benchmark", interrupted), redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()) as stderr:
                ssh_factory.return_value.get_transport.return_value = sftp.get_channel().get_transport()
                self.assertEqual(main(), 1)
                self.assertFalse(any(call.args[:2] == (socket.SOL_SOCKET, socket.SO_SNDBUF)
                                     for call in connect.return_value.setsockopt.call_args_list))
            report = json.loads(output.read_text())
            self.assertEqual(report["status"], "failed")
            self.assertEqual(len(report["results"]), 1)
            self.assertNotIn("sensitive", stderr.getvalue())
            self.assertNotIn("sensitive", output.read_text())

    def test_scheduling_context_and_trace_restore_after_exception(self):
        previous = sys.getswitchinterval()
        with self.assertRaisesRegex(RuntimeError, "test"):
            with thread_switch_interval(0.001):
                self.assertEqual(sys.getswitchinterval(), 0.001)
                raise RuntimeError("test")
        self.assertEqual(sys.getswitchinterval(), previous)
        stats = CallTimes()
        for seconds in (0.0002, 0.003, 0.007, 0.020, 0.040, 0.100, 0.300):
            stats.add(seconds)
        self.assertEqual(stats.calls, 7)
        self.assertEqual(len(stats.histogram), 7)
        self.assertAlmostEqual(stats.seconds, 0.4702)

    def test_delayed_ack_fixture_keeps_sftp_frames_and_readback_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            source = root / "source.lsv"
            source.write_bytes(b"save" * 100000)
            with sftp_session(remote, server_class=DelayedWriteStatusServer) as sftp, \
                    redirect_stdout(io.StringIO()):
                rows = run_benchmark(sftp, source, "/", repeats=2,
                                     methods=("putfo", "legacy", "transport"))
            self.assertTrue(all(row["sha256_ok"] for row in rows))
            self.assertEqual(list(remote.iterdir()), [])

    def test_all_methods_measure_stages_and_leave_source_and_storage_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            original = remote / "real-save.lsv"
            original.write_bytes(b"never modify")
            source = root / "source.lsv"
            content = b"save data" * 10000
            source.write_bytes(content)
            before = source.stat()
            with sftp_session(remote) as sftp, redirect_stdout(io.StringIO()) as output:
                results = run_benchmark(sftp, source, "/", repeats=1)
            self.assertEqual(source.read_bytes(), content)
            self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(list(remote.iterdir()), [original])
            self.assertEqual(original.read_bytes(), b"never modify")
            self.assertEqual({row["method"] for row in results}, set(METHODS))
            self.assertEqual(len(output.getvalue().splitlines()), len(METHODS))
            for row in results:
                self.assertTrue(row["sha256_ok"])
                for field in ("open_seconds", "write_seconds", "close_seconds", "sha256_seconds",
                              "transfer_seconds", "operation_seconds", "transfer_mib_s"):
                    self.assertGreater(row[field], 0)
                self.assertGreaterEqual(row["operation_seconds"], row["transfer_seconds"])
                self.assertEqual(row["write_requests"], 3)
                json.dumps(row)

    def test_failed_benchmark_cleans_only_its_scratch_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            (remote / "config.yaml").write_bytes(b"existing config")
            source = root / "source.lsv"
            source.write_bytes(b"save")
            with sftp_session(remote, fail_writes=True) as sftp:
                with self.assertRaises(IOError):
                    run_benchmark(sftp, source, "/", methods=("transport",))
            self.assertEqual([p.name for p in remote.iterdir()], ["config.yaml"])
            self.assertEqual((remote / "config.yaml").read_bytes(), b"existing config")


if __name__ == "__main__":
    unittest.main()
