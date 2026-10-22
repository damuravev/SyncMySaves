from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core.backup import BackupManager
from core.local_transport import LocalTransport
from core.normalized_transport import NormalizedTransport
from core.progress import ProgressWriter, ScanProgress
from core.sync_engine import SyncEngine


class ScanProgressTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_local_nested_and_empty_directories_have_monotonic_counts(self):
        (self.root / "empty").mkdir()
        nested = self.root / "slot/nested"
        nested.mkdir(parents=True)
        (self.root / "save.sav").write_bytes(b"save")
        (nested / "another.sav").write_bytes(b"another")
        events = []
        transport = LocalTransport(self.root)
        files = transport.scan_with_progress(events.append)
        self.assertEqual(files, transport.scan())
        self.assertEqual(events[0]["scan_files_found"], 0)
        self.assertFalse(events[0]["scan_complete"])
        final = events[-1]
        self.assertTrue(final["scan_complete"])
        self.assertEqual(final["scan_files_found"], 2)
        self.assertEqual((final["scan_directories_done"], final["scan_directories_found"]), (4, 4))
        for field in ("scan_files_found", "scan_directories_done", "scan_directories_found"):
            self.assertEqual([event[field] for event in events], sorted(event[field] for event in events))

    def test_missing_directory_reports_completion_with_no_files(self):
        events = []
        self.assertEqual(LocalTransport(self.root / "missing").scan_with_progress(events.append), {})
        self.assertTrue(events[-1]["scan_complete"])
        self.assertEqual(events[-1]["scan_files_found"], 0)

    def test_thousands_of_files_do_not_create_thousands_of_updates(self):
        events = []
        now = [0.0]
        with patch("core.progress.time.monotonic", side_effect=lambda: now[0]):
            progress = ScanProgress(events.append)
            for _ in range(10000):
                progress.file_found()
            self.assertEqual(len(events), 1)
            now[0] = 0.25
            progress.file_found()
            progress.directory_done()
            progress.finish()
        self.assertEqual(len(events), 3)
        self.assertEqual(events[-1]["scan_files_found"], 10001)
        self.assertTrue(events[-1]["scan_complete"])

    def test_game_reports_each_side_and_final_scan_to_callback_and_console(self):
        left, right = self.root / "left", self.root / "right"
        left.mkdir()
        right.mkdir()
        (left / "save.sav").write_bytes(b"save")
        events = []
        logger = Mock()
        engine = SyncEngine(logger, False, 1, True, False, ".tmp", BackupManager(self.root / "backups"), events.append)
        stats = engine.sync_game("game", "Game", LocalTransport(left), LocalTransport(right),
                                 left_name="Windows", right_name="хранилище")
        self.assertEqual((stats.copied, stats.failed), (1, 0))
        completed = [event for event in events if event.get("scan_complete")]
        self.assertEqual([(e["scan_stage"], e["scan_side"], e["scan_side_index"], e["scan_files_found"])
                          for e in completed],
                         [("initial", "Windows", 1, 1), ("initial", "хранилище", 2, 0),
                          ("final", "Windows", 1, 1), ("final", "хранилище", 2, 1)])
        messages = [call.args[0] % call.args[1:] for call in logger.info.call_args_list]
        self.assertTrue(any("Сканирование Windows (1/2)" in message and "Найдено файлов: 1" in message
                            for message in messages))
        self.assertTrue(any("Итоговый обход хранилище (2/2)" in message for message in messages))
        self.assertTrue(all(event["phase"] == "scan" for event in completed))

    def test_scan_failure_does_not_report_success_or_modify_saves(self):
        events = []
        engine = SyncEngine(Mock(), False, 1, True, False, ".tmp", BackupManager(self.root / "backups"), events.append)
        with patch("core.local_transport.os.scandir", side_effect=PermissionError("denied")):
            stats = engine.sync_game("game", "Game", LocalTransport(self.root), LocalTransport(self.root / "other"))
        self.assertEqual(stats.failed, 1)
        self.assertFalse(any(event.get("scan_complete") for event in events))

    def test_slow_duplicate_name_check_is_visible_until_normalization_finishes(self):
        from test_unicode_paths import ExactNameTransport, nfd
        raw = ExactNameTransport()
        raw.put("Иван/мой save.sav", b"same")
        raw.put(nfd("Иван/мой save.sav"), b"same")
        events = []
        normalized = NormalizedTransport(raw, ".tmp", "хранилище")
        self.assertEqual(len(normalized.scan(progress_callback=events.append)), 1)
        checks = [event for event in events if event.get("scan_entry_type") == "file"]
        self.assertEqual(len(checks), 1)
        self.assertFalse(checks[0]["scan_complete"])
        self.assertIn("Проверка", checks[0]["message"])
        self.assertTrue(events[-1]["scan_complete"])
        self.assertFalse(any(event.get("scan_complete") for event in events[:-1]))

    def test_cli_logs_scan_progress_in_dry_run_and_writes_ui_payload(self):
        left, right = self.root / "left", self.root / "shared/game"
        left.mkdir()
        right.mkdir(parents=True)
        (left / "save.sav").write_bytes(b"save")
        config = self.root / "config.yaml"
        config.write_text("runtime: {platform: windows}\nstorage: {mode: local}\n"
                          "paths: {local_sync_root: shared}\ngames: {game: {windows: left}}\n")
        app = Path(__file__).resolve().parents[1]
        result = subprocess.run([sys.executable, str(app / "sync_my_saves.py"), "--config", str(config), "--dry-run"],
                                cwd=self.root, capture_output=True, encoding="utf-8",
                                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Сканирование Windows (1/2)", result.stderr)
        self.assertIn("Найдено файлов: 1", result.stderr)
        self.assertIn("Сканирование общее хранилище (2/2)", result.stderr)
        self.assertFalse((right / "save.sav").exists())
        ui = self.root / "progress.json"
        writer = ProgressWriter(str(ui))
        writer.set_game(1, 2)
        LocalTransport(left).scan_with_progress(lambda event: writer({**event, "phase": "scan", "scan_side": "Windows"}))
        payload = json.loads(ui.read_text())
        self.assertEqual(payload["scan_side"], "Windows")
        self.assertEqual(payload["scan_files_found"], 1)
        self.assertEqual(payload["game_index"], 1)
        self.assertTrue(payload["scan_complete"])
