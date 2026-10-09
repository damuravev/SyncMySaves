from __future__ import annotations

import io
import json
import queue
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import paramiko

from benchmark_sftp import METHODS, run_benchmark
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
