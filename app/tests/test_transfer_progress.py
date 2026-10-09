from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.progress import ProgressWriter, current_speed_bps


class TransferProgressTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.clock = patch("core.progress.time.monotonic", side_effect=lambda: self.now)
        self.wall = patch("core.progress.time.time", side_effect=lambda: self.now)
        self.clock.start()
        self.wall.start()
        self.addCleanup(self.clock.stop)
        self.addCleanup(self.wall.stop)

    def test_sliding_window_and_ui_decay_without_new_worker_events(self):
        progress = ProgressWriter(None)
        progress({"phase": "copy", "transfer_active": True})
        self.now += 2
        event = {"phase": "copy", "bytes_delta": 2000}
        progress(event)
        self.assertEqual(event["bytes_delta"], 2000)
        self.assertEqual(progress.payload["current_speed_bps"], 1000)
        progress({"phase": "copy", "transfer_active": False})
        payload = progress.payload
        self.assertEqual(current_speed_bps(payload, self.now + 2), 500)
        self.assertEqual(current_speed_bps(payload, self.now + 4), 200)
        self.assertEqual(current_speed_bps(payload, self.now + 5), 0)
        self.assertEqual(payload["average_speed_bps"], 1000)

    def test_partial_window_interpolates_long_write_and_expires_old_bytes(self):
        progress = ProgressWriter(None)
        progress({"phase": "copy", "transfer_active": True})
        self.now += 10
        progress({"phase": "copy", "bytes_delta": 10000})
        self.assertEqual(progress.payload["current_speed_bps"], 1000)
        self.assertEqual(current_speed_bps(progress.payload, self.now + 2), 600)
        self.now += 1
        progress({"phase": "copy", "bytes_delta": 5000})
        self.assertEqual(progress.payload["current_speed_bps"], 1800)
        self.assertEqual(progress.payload["average_speed_bps"], 15000 / 11)

    def test_idle_between_files_and_metadata_work_do_not_reduce_average(self):
        progress = ProgressWriter(None)
        for size in (2000, 4000):
            progress({"phase": "copy", "transfer_active": True})
            self.now += 2
            progress({"phase": "copy", "bytes_delta": size})
            progress({"phase": "copy", "transfer_active": False})
            for phase in ("verify", "backup", "compare", "scan"):
                self.now += 100
                progress({"phase": phase})
        self.assertEqual(progress.payload["bytes_transferred"], 6000)
        self.assertEqual(progress.payload["transfer_elapsed_seconds"], 4)
        self.assertEqual(progress.payload["average_speed_bps"], 1500)
        self.assertEqual(progress.payload["current_speed_bps"], 0)

    def test_progress_io_is_throttled_but_byte_count_and_phase_changes_are_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.json"
            progress = ProgressWriter(str(path))
            event = {"phase": "copy", "path": "save", "transfer_active": True,
                     "file_bytes_total": 1000}
            with patch.object(Path, "write_text", autospec=True, wraps=Path.write_text) as write:
                progress(event)
                for index in range(1, 101):
                    self.now += 0.01
                    progress({**event, "bytes_delta": 10, "file_bytes_done": index * 10})
                self.assertLessEqual(write.call_count, 6)
                self.assertEqual(progress.bytes_transferred, 1000)
                before = write.call_count
                progress({"phase": "verify"})
                self.assertEqual(write.call_count, before + 1)
            # Actual disk write after the throttle interval, final count intact.
            self.now += 1
            progress({"phase": "scan"})
            self.assertEqual(json.loads(path.read_text())["bytes_transferred"], 1000)

    def test_scan_dry_run_empty_and_clock_skew_are_safe(self):
        progress = ProgressWriter(None)
        for phase in ("scan", "backup", "copy"):
            progress({"phase": phase})
        self.assertEqual(progress.payload["average_speed_bps"], 0)
        self.assertEqual(current_speed_bps(progress.payload), 0)
        self.assertEqual(current_speed_bps({}), 0)
        progress({"phase": "copy", "transfer_active": True})
        self.now += 1
        progress({"phase": "copy", "bytes_delta": 1000})
        self.assertGreaterEqual(current_speed_bps(progress.payload, 0), 0)


if __name__ == "__main__":
    unittest.main()
