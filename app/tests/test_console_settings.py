from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

import yaml

from console_settings import main as probe_completion
from core.config import load_config
from core.console import wait_on_exit
from core.errors import ConfigError, SyncMySavesError, TransportError
from core.sync_engine import SyncStats
from sync_my_saves import main as run


class ConsoleSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="save sync console policy ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.common = self.root / "config.yaml"
        self.device = self.root / "device.yaml"
        self.shared = self.root / "shared"
        self.saves = self.root / "saves"
        self.shared.mkdir()
        self.saves.mkdir()
        self.logfile = self.root / "private logs/syncmysaves.log"
        self.write(self.common, {"console": {"wait_on_exit": False}, "games": {"game": {}}})
        self.write(self.device, {"runtime": {"platform": "linux"}, "storage": {"mode": "local"},
                                 "paths": {"local_sync_root": str(self.shared)},
                                 "logging": {"directory": str(self.logfile.parent)},
                                 "notifications": {"warning": True, "error": True},
                                 "games": {"game": {"path": str(self.saves)}}})

    def write(self, path, data):
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    def test_default_true_and_boolean_validation(self):
        self.assertTrue(wait_on_exit({}))
        self.assertTrue(wait_on_exit({"console": {"wait_on_exit": True}}))
        self.assertFalse(wait_on_exit(load_config(self.common).raw))
        for value in ("false", 0, 1, None, []):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                self.write(self.common, {"console": {"wait_on_exit": value}})
                load_config(self.common)
        for value in (None, [], "false"):
            with self.subTest(section=value), self.assertRaises(ConfigError):
                wait_on_exit({"console": value})

    def test_probe_respects_custom_profile_device_override_and_keeps_failures_visible(self):
        args = ["--config", str(self.common), "--device-config", self.device.name]
        # Never close on a profile whose diagnostics could not be retained.
        self.assertEqual(probe_completion(args), 0)
        self.logfile.parent.mkdir()
        self.logfile.touch()
        self.assertEqual(probe_completion(args), 10)
        device = yaml.safe_load(self.device.read_text())
        device["console"] = {"wait_on_exit": True}
        self.write(self.device, device)
        self.assertEqual(probe_completion(args), 0)
        device.pop("console")
        device["setup"] = {"configured": False}
        self.write(self.device, device)
        self.assertEqual(probe_completion(args), 0)
        self.common.write_text("invalid: [", encoding="utf-8")
        self.assertEqual(probe_completion(args), 0)

    def test_disabled_completion_adds_actual_log_path_to_all_error_notifications(self):
        cases = ((SyncStats(copied=1, failed=1), 2, "warning"),
                 (TransportError("Нет подключения"), 3, "warning"),
                 (SyncMySavesError("Ошибка сохранения"), 1, "error"),
                 (RuntimeError("Неожиданная ошибка"), 1, "error"))
        for outcome, code, kind in cases:
            with self.subTest(outcome=outcome):
                result = self.root / "result.json"
                operation = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with patch("sys.argv", ["run", "--config", str(self.common), "--result-file", str(result)]), \
                        patch("sync_my_saves.setup_logging", return_value=Mock()), \
                        patch("sync_my_saves.NotificationManager") as manager, \
                        patch("sync_my_saves.SyncEngine.sync_game", **operation):
                    self.assertEqual(run(), code)
                base = json.loads(result.read_text(encoding="utf-8"))["message"]
                manager.return_value.send.assert_called_once_with(
                    kind, "SyncMySaves", f"{base}\nПодробности — в журнале: {self.logfile}")

    def test_waiting_enabled_or_ui_mode_leaves_notification_text_unchanged(self):
        for enabled, extra in ((True, []), (False, ["--ui-mode"])):
            self.write(self.common, {"console": {"wait_on_exit": enabled}, "games": {"game": {}}})
            with self.subTest(enabled=enabled, arguments=extra), \
                    patch("sys.argv", ["run", "--config", str(self.common), *extra]), \
                    patch("sync_my_saves.setup_logging", return_value=Mock()), \
                    patch("sync_my_saves.NotificationManager") as manager, \
                    patch("sync_my_saves.SyncEngine.sync_game", side_effect=TransportError("Нет подключения")):
                self.assertEqual(run(), 3)
            manager.return_value.send.assert_called_once_with("warning", "SyncMySaves", "Нет подключения")

    def test_endpoint_failure_uses_downloaded_console_policy_and_original_log_path(self):
        self.write(self.common, {"console": {"wait_on_exit": True}, "games": {}})

        def fail_after_download(*args, **kwargs):
            self.write(self.common, {"console": {"wait_on_exit": False}, "games": {}})
            raise TransportError("Адрес сервера изменился")

        with patch("sys.argv", ["run", "--config", str(self.common)]), \
                patch("sync_my_saves.setup_logging", return_value=Mock()), \
                patch("sync_my_saves.NotificationManager") as manager, \
                patch("sync_my_saves.exchange_catalogue", side_effect=fail_after_download):
            self.assertEqual(run(), 3)
        manager.return_value.send.assert_called_once_with(
            "warning", "SyncMySaves", f"Адрес сервера изменился\nПодробности — в журнале: {self.logfile}")

    def test_early_setup_failure_is_logged_before_quiet_completion(self):
        with patch("sys.argv", ["run", "--config", str(self.common)]), \
                patch("core.connection_setup.ensure_connection_setup", side_effect=ConfigError("Ошибка истории")), \
                patch("sync_my_saves.NotificationManager") as manager, \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            try:
                self.assertEqual(run(), 1)
                self.assertIn("Ошибка истории", self.logfile.read_text(encoding="utf-8"))
                self.assertIn(str(self.logfile), manager.return_value.send.call_args.args[2])
                self.assertEqual(probe_completion(["--config", str(self.common)]), 10)
            finally:
                import logging
                logger = logging.getLogger("syncmysaves")
                for handler in logger.handlers[:]:
                    logger.removeHandler(handler)
                    handler.close()


if __name__ == "__main__":
    unittest.main()
