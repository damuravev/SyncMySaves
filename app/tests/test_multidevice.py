from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from core.config import load_config
from core.sync_engine import SyncStats
from core.transport_factory import create_game_transports, game_state_scope
from sync_my_saves import main


class MultiDeviceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        logging = patch("sync_my_saves.setup_logging", return_value=Mock())
        logging.start()
        self.addCleanup(logging.stop)

    def write_yaml(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    def device(self, name, platform, games, *, common=None):
        path = self.root / name / "config.yaml"
        self.write_yaml(path, common or {"games": {
            "a": {"name": "Game A", "windows": "foreign-legacy-path",
                  "path_templates": {"windows": ["foreign-path"], "linux": ["/foreign"]}},
            "b": {"name": "Game B"}}})
        self.write_yaml(path.with_name("device.yaml"), {
            "runtime": {"platform": platform}, "storage": {"mode": "local"},
            "paths": {"local_sync_root": str(self.shared)}, "games": games,
        })
        return path

    def run_sync(self, path, *args):
        with patch("sys.argv", ["sync_my_saves", "--config", str(path), *args]), patch("builtins.print"):
            self.assertEqual(main(), 0)

    def sync_result(self, path, *args, expected_code=0):
        result_file = self.root / "result.json"
        with patch("sys.argv", ["sync_my_saves", "--config", str(path), "--result-file", str(result_file), *args]), \
                patch("sync_my_saves.NotificationManager") as notifications:
            self.assertEqual(main(), expected_code)
        result = json.loads(result_file.read_text(encoding="utf-8"))
        notifications.return_value.send.assert_called_once_with(result["status"], "SyncMySaves", result["message"])
        return result["message"]

    def test_summary_counts_changed_games_once_and_separates_unchanged_and_skipped(self):
        changed, unchanged = self.root / "changed", self.root / "unchanged"
        changed.mkdir()
        unchanged.mkdir()
        for name in ("slot1.sav", "slot2.sav"):
            (changed / name).write_text("new save")
        path = self.device("summary", "linux", {
            "changed": {"path": str(changed)}, "unchanged": {"path": str(unchanged)},
            "missing": {"path": str(self.root / "missing")}, "disabled": {"enabled": False},
        }, common={"games": {name: {} for name in ("changed", "unchanged", "missing", "disabled", "unbound")}})
        self.assertEqual(self.sync_result(path), "Обновлено игр: 1. Пропущено: 3. Обновлено файлов: 2.")
        self.assertEqual(self.sync_result(path), "Обновлено игр: 0. Пропущено: 3. Обновлено файлов: 0.")

    def test_summary_counts_a_game_with_only_deletions(self):
        local = self.root / "local"
        local.mkdir()
        save = local / "save.sav"
        save.write_text("save")
        path = self.device("deletion-summary", "linux", {"a": {"path": str(local)}}, common={
            "games": {"a": {}}, "sync": {"delete_missing_files": True}})
        self.sync_result(path)
        save.unlink()
        self.assertEqual(self.sync_result(path), "Обновлено игр: 1. Пропущено: 0. Обновлено файлов: 0.")
        self.assertFalse((self.shared / "a/save.sav").exists())
        self.assertEqual(self.sync_result(path), "Обновлено игр: 0. Пропущено: 0. Обновлено файлов: 0.")

    def test_warning_summary_includes_partial_updates_skips_and_errors(self):
        local = self.root / "local"
        local.mkdir()
        path = self.device("warning-summary", "linux", {
            name: {"path": str(local)} for name in ("partial", "deleted", "failed")
        }, common={"games": {name: {} for name in ("partial", "deleted", "failed", "unbound")}})
        with patch("sync_my_saves.SyncEngine.sync_game", side_effect=[
                SyncStats(copied=2, failed=1), SyncStats(deleted=1), SyncStats(failed=1)]):
            self.assertEqual(self.sync_result(path, expected_code=2),
                             "Обновлено игр: 2. Пропущено: 1. Обновлено файлов: 2. Ошибок: 2.")

    def test_dry_run_summary_describes_planned_updates_without_copying(self):
        local = self.root / "local"
        local.mkdir()
        (local / "save.sav").write_text("save")
        path = self.device("preview-summary", "linux", {"a": {"path": str(local)}}, common={"games": {"a": {}}})
        self.assertEqual(self.sync_result(path, "--dry-run"),
                         "Пробный запуск. Будет обновлено игр: 1. Пропущено: 0. Будет обновлено файлов: 1.")
        self.assertFalse((self.shared / "a/save.sav").exists())

    def test_five_devices_choose_independent_subsets_and_same_os_paths(self):
        platforms = ("windows", "windows", "linux", "steamos", "linux")
        choices = (("a",), ("b",), ("a", "b"), (), ("b",))
        for game_id in ("a", "b"):
            directory = self.shared / game_id
            directory.mkdir()
            (directory / "save.sav").write_text(game_id)
        for index, (platform, ids) in enumerate(zip(platforms, choices)):
            with self.subTest(device=index, platform=platform):
                games = {}
                for game_id in ids:
                    local = self.root / f"saves-{index}" / game_id
                    local.mkdir(parents=True)
                    games[game_id] = {"path": str(local)}
                path = self.device(f"device-{index}", platform, games)
                device_bytes = path.with_name("device.yaml").read_bytes()
                config = load_config(path)
                self.assertEqual({game.game_id for game in config.games}, set(ids))
                self.run_sync(path)
                for game_id in ids:
                    self.assertEqual((self.root / f"saves-{index}" / game_id / "save.sav").read_text(), game_id)
                self.assertEqual(path.with_name("device.yaml").read_bytes(), device_bytes)
                for game_id in {"a", "b"} - set(ids):
                    self.assertFalse((self.root / f"saves-{index}" / game_id).exists())

    def test_local_disable_and_empty_selection_never_use_shared_path_hints(self):
        path = self.device("device", "windows", {"a": {"enabled": False, "path": "elsewhere"}})
        config = load_config(path)
        self.assertEqual(config.games, ())
        self.assertEqual(len(config.skipped_games), 2)
        self.run_sync(path, "--dry-run")

    def test_missing_local_directory_does_not_propagate_deletions(self):
        local = self.root / "local"
        local.mkdir()
        (local / "save.sav").write_text("save")
        common = {"games": {"a": {}}, "sync": {"delete_missing_files": True}}
        path = self.device("device", "linux", {"a": {"path": str(local)}}, common=common)
        self.run_sync(path)
        local.rename(self.root / "removed-or-unmounted")
        self.run_sync(path)
        self.assertEqual((self.shared / "a/save.sav").read_text(), "save")
        self.assertFalse(local.exists())

    def test_changing_local_or_shared_root_starts_new_deletion_state(self):
        local = self.root / "local"
        local.mkdir()
        (local / "save.sav").write_text("save")
        common = {"games": {"a": {}}, "sync": {"delete_missing_files": True}}
        path = self.device("device", "windows", {"a": {"path": str(local)}}, common=common)
        self.run_sync(path)
        original = load_config(path)
        scope = game_state_scope(original, original.games[0])
        new_local = self.root / "new-local"
        new_local.mkdir()
        device = yaml.safe_load(path.with_name("device.yaml").read_text())
        device["games"]["a"]["path"] = str(new_local)
        self.write_yaml(path.with_name("device.yaml"), device)
        changed = load_config(path)
        self.assertNotEqual(game_state_scope(changed, changed.games[0]), scope)
        self.run_sync(path)
        self.assertEqual((new_local / "save.sav").read_text(), "save")
        self.assertTrue((self.shared / "a/save.sav").exists())
        device["paths"]["local_sync_root"] = str(self.root / "new-shared")
        (self.root / "new-shared").mkdir()
        self.write_yaml(path.with_name("device.yaml"), device)
        changed_root = load_config(path)
        self.assertNotEqual(game_state_scope(changed_root, changed_root.games[0]),
                            game_state_scope(changed, changed.games[0]))
        self.run_sync(path)
        self.assertEqual((self.root / "new-shared/a/save.sav").read_text(), "save")

    def test_missing_shared_root_or_game_never_deletes_local_saves(self):
        local = self.root / "local"
        local.mkdir()
        (local / "save.sav").write_text("save")
        path = self.device("device", "linux", {"a": {"path": str(local)}}, common={
            "games": {"a": {}}, "sync": {"delete_missing_files": True}})
        self.run_sync(path)
        (self.shared / "a").rename(self.shared / "unavailable-game")
        with patch("sys.argv", ["sync_my_saves", "--config", str(path)]):
            self.assertEqual(main(), 2)
        self.assertEqual((local / "save.sav").read_text(), "save")
        self.shared.rename(self.root / "unmounted")
        with patch("sys.argv", ["sync_my_saves", "--config", str(path)]):
            self.assertEqual(main(), 3)
        self.assertEqual((local / "save.sav").read_text(), "save")
        self.assertFalse(self.shared.exists())

    def test_download_pins_legacy_paths_locally_before_replacing_catalogue(self):
        local = self.root / "original-saves"
        local.mkdir()
        path = self.device("legacy", "windows", {}, common={
            "config_sync": {"enabled": True},
            "games": {"a": {"windows": str(local)}}})
        device = yaml.safe_load(path.with_name("device.yaml").read_text())
        del device["games"]
        device["paths"]["local_sync_root"] = str(self.shared)
        self.write_yaml(path.with_name("device.yaml"), device)
        remote = self.shared / ".syncmysaves/config.yaml"
        self.write_yaml(remote, {"config_sync": {"enabled": True}, "games": {
            "a": {"windows": "another-pc-path"}, "b": {"windows": "not-installed"}}})
        os.utime(path, (1000, 1000))
        os.utime(remote, (2000, 2000))
        self.run_sync(path, "--config-sync-only")
        self.assertEqual(path.read_bytes(), remote.read_bytes())
        config = load_config(path)
        self.assertEqual([(game.game_id, game.local_path) for game in config.games], [("a", str(local))])
        self.assertEqual(config.device_raw["games"], {"a": {"path": str(local), "enabled": True}})

    def test_config_only_bootstraps_without_any_local_games(self):
        path = self.device("empty", "linux", {}, common={"config_sync": {"enabled": True}, "games": {}})
        remote = self.shared / ".syncmysaves/config.yaml"
        self.write_yaml(remote, {"config_sync": {"enabled": True}, "games": {
            "a": {"path_templates": {"linux": ["/other-linux/saves"]}}}})
        device_bytes = path.with_name("device.yaml").read_bytes()
        os.utime(path, (0, 0))
        self.run_sync(path, "--config-sync-only")
        self.assertEqual(path.read_bytes(), remote.read_bytes())
        self.assertEqual(load_config(path).games, ())
        self.assertEqual(path.with_name("device.yaml").read_bytes(), device_bytes)

    def test_legacy_connection_settings_survive_download_with_explicit_game_selection(self):
        path = self.root / "legacy-connection/config.yaml"
        self.write_yaml(path, {"runtime": {"platform": "windows"}, "storage": {"mode": "local"},
                              "paths": {"local_sync_root": str(self.shared)},
                              "config_sync": {"enabled": True}, "games": {}})
        self.write_yaml(path.with_name("device.yaml"), {"games": {}, "sftp": {"auth": {"password": "private"}}})
        remote = self.shared / ".syncmysaves/config.yaml"
        self.write_yaml(remote, {"config_sync": {"enabled": True}, "games": {"a": {"name": "Game A"}}})
        os.utime(path, (1000, 1000))
        self.run_sync(path, "--config-sync-only")
        config = load_config(path)
        self.assertEqual(config.storage_mode, "local")
        self.assertEqual(config.local_sync_root, str(self.shared))
        self.assertEqual(config.platform, "windows")
        self.assertIsInstance(config.device_raw["sftp"]["auth"]["password"], str)
        self.assertEqual(config.section("sftp")["auth"]["password"], "private")
        self.assertNotIn("private", remote.read_text())
        self.assertEqual(path.read_bytes(), remote.read_bytes())

    def test_local_directory_disappearing_after_preflight_never_recreates_or_deletes(self):
        local = self.root / "local"
        local.mkdir()
        (local / "save.sav").write_text("save")
        path = self.device("device", "linux", {"a": {"path": str(local)}}, common={
            "games": {"a": {}}, "sync": {"delete_missing_files": True}})
        self.run_sync(path)

        def disappear(*args):
            local.rename(self.root / "unmounted-local")
            return create_game_transports(*args)

        with patch("sync_my_saves.create_game_transports", side_effect=disappear), \
                patch("sys.argv", ["sync_my_saves", "--config", str(path)]):
            self.assertEqual(main(), 2)
        self.assertEqual((self.shared / "a/save.sav").read_text(), "save")
        self.assertFalse(local.exists())

    def test_local_storage_root_overrides_legacy_common_root(self):
        path = self.device("override", "windows", {}, common={
            "paths": {"windows_sync_root": "foreign-root"}, "games": {}})
        self.assertEqual(load_config(path).local_sync_root, str(self.shared))


if __name__ == "__main__":
    unittest.main()
