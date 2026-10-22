from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from core.brand_migration import (BARRIER, RECEIPT, SERVER_MARKER, SERVER_VERSION,
                                 check_server_barrier, run_migration)
from core.config import load_config
from core.config_history import cleanup_config_history
from core.connection_setup import ensure_connection_setup
from core.credentials import key_path, protect_secrets
from core.errors import ConfigError, SyncMySavesError, TransportError
from core.lock import SingleInstanceLock
from core.state import StateStore
from core.transport_factory import game_state_scope
from core.yaml_edit import editor, read_yaml
from sync_my_saves import main


class BrandMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="syncmysaves переход ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "SyncMySaves игры"
        self.config = self.root / "config/config.yaml"
        self.config.parent.mkdir(parents=True)
        self.device = self.config.with_name("device.yaml")
        layout = patch("core.layout.ROOT", self.root)
        layout.start()
        self.addCleanup(layout.stop)
        self.shared = self.base / "Общие сохранения"
        self.remote_config = self.shared / ".syncmysaves/config.yaml"
        self.remote_config.parent.mkdir(parents=True)
        self.local = self.base / "Игра с пробелами"
        self.local.mkdir()
        (self.local / "slot.sav").write_bytes(b"save-data")
        (self.shared / "bg3").mkdir()
        shutil.copy2(self.local / "slot.sav", self.shared / "bg3/slot.sav")
        self.config.write_text("# Локальный старый конфиг\nconfig_sync:\n  enabled: true\n"
                               "  directory: '.savesync' # служебная папка\n"
                               "sync: {temp_suffix: '.savesync.tmp', delete_missing_files: true}\n"
                               "games:\n  bg3: {name: 'Игра', filters: {exclude: {glob: ['*.bak']}}}\n", encoding="utf-8")
        self.device.write_text("# Мои настройки\nsetup: {configured: true}\n"
                               "runtime: {platform: linux, lock_file: .savesync.lock}\n"
                               "storage: {mode: local}\n"
                               f"paths: {{local_sync_root: '{self.shared}'}}\n"
                               "notifications: {success: false}\n"
                               f"games:\n  bg3: {{path: '{self.local}', enabled: true}} # мой путь\n", encoding="utf-8")
        self.remote_config.write_text("# Актуальный серверный конфиг\nconfig_sync:\n  enabled: true\n"
                                      "  directory: '.syncmysaves' # мой комментарий\n"
                                      "sync: {temp_suffix: '.syncmysaves.tmp', delete_missing_files: true}\n"
                                      "games:\n  bg3: {name: 'Игра', filters: {exclude: {glob: ['*.bak']}}}\n", encoding="utf-8")
        os.utime(self.remote_config, (1000, 1000))
        os.utime(self.config, (2000, 2000))  # Stale local copy is NEWER.
        (self.shared / ".savesync").write_bytes(BARRIER)
        (self.shared / SERVER_MARKER).write_bytes(SERVER_VERSION)
        config = load_config(self.config)
        self.scope = game_state_scope(config, config.games[0])
        self.state = self.root / "data/state"
        StateStore(self.state).save_paths(self.scope, "bg3", {"slot.sav"})
        (self.root / "data/backups/20000101_000000_000000").mkdir(parents=True)
        (self.root / "data/backups/20000101_000000_000000/keep.sav").write_bytes(b"old backup")
        os.utime(self.root / "data/backups/20000101_000000_000000", (1000, 1000))
        (self.root / "data/logs").mkdir()
        (self.root / "data/logs/savesync.log").write_text("Прежний журнал\n", encoding="utf-8")
        (self.config.parent / "history").mkdir()
        (self.config.parent / "history/config_20000101_000000_000000.yaml").write_text("games: {}\n")
        self.output = io.StringIO()
        capture = patch("sys.stdout", self.output)
        capture.start()
        self.addCleanup(capture.stop)

    def snapshot(self, root):
        return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in root.rglob("*") if p.is_file()}

    def apply(self):
        run_migration(self.config, apply=True)

    def test_read_only_check_preserves_every_local_and_remote_file(self):
        before = self.snapshot(self.base)
        run_migration(self.config)
        self.assertEqual(self.snapshot(self.base), before)
        self.assertIn("Данные не изменены", self.output.getvalue())

    def test_authoritative_server_wins_even_with_newer_stale_local_config(self):
        remote = self.snapshot(self.shared)
        state = self.snapshot(self.state)
        previous_device = read_yaml(self.device)
        self.apply()
        self.assertEqual(self.config.read_bytes(), self.remote_config.read_bytes())
        self.assertEqual(self.config.stat().st_mtime, 1000)
        self.assertEqual(self.snapshot(self.shared), remote)
        self.assertEqual({k: v for k, v in self.snapshot(self.state).items() if not k.startswith("brand-migration/")}, state)
        expected = deepcopy(previous_device)
        expected["runtime"]["lock_file"] = ".syncmysaves.lock"
        self.assertEqual(read_yaml(self.device), expected)
        self.assertIn("# мой путь", self.device.read_text(encoding="utf-8"))
        self.assertIn("# мой комментарий", self.config.read_text(encoding="utf-8"))
        config = load_config(self.config)
        self.assertEqual(game_state_scope(config, config.games[0]), self.scope)
        self.assertEqual(config.games[0].game_id, "bg3")
        self.assertFalse(config.section("notifications")["success"])

    def test_old_normal_entrypoint_stops_without_rewriting_profiles(self):
        before = self.snapshot(self.base)
        with self.assertRaisesRegex(ConfigError, "переход с SaveSync"):
            ensure_connection_setup(self.config, allow_prompt=False)
        self.assertEqual(self.snapshot(self.base), before)

    def test_missing_or_damaged_barrier_marker_and_legacy_directory_stop(self):
        for failure in ("missing-barrier", "bad-barrier", "old-directory", "missing-marker"):
            with self.subTest(failure=failure):
                barrier = self.shared / ".savesync"
                if barrier.is_dir():
                    barrier.rmdir()
                barrier.write_bytes(BARRIER)
                (self.shared / SERVER_MARKER).write_bytes(SERVER_VERSION)
                if failure == "missing-barrier":
                    barrier.unlink()
                elif failure == "bad-barrier":
                    barrier.write_bytes(b"wrong barrier")
                elif failure == "old-directory":
                    barrier.unlink()
                    barrier.mkdir()
                else:
                    (self.shared / SERVER_MARKER).unlink()
                before = self.snapshot(self.base)
                with self.assertRaises(ConfigError):
                    self.apply()
                after = self.snapshot(self.base)
                self.assertEqual({k: v for k, v in after.items() if not k.endswith(".lock")},
                                 {k: v for k, v in before.items() if not k.endswith(".lock")})

    def test_lost_game_binding_missing_path_or_state_stops_without_changes(self):
        original = self.remote_config.read_text(encoding="utf-8")
        self.remote_config.write_text(original.replace("  bg3:", "  other:"), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "ID игр"):
            self.apply()
        self.remote_config.write_text(original, encoding="utf-8")
        state_path = next(self.state.glob("*.json"))
        state_path.rename(state_path.with_suffix(".saved"))
        with self.assertRaisesRegex(ConfigError, "прежнее состояние"):
            self.apply()
        self.assertFalse((self.config.parent / RECEIPT).exists())

    def test_changed_endpoint_or_filters_are_read_from_server_without_overwriting_device(self):
        # A new remote policy is accepted, while all device data stays local.
        original = read_yaml(self.device)
        text = self.remote_config.read_text(encoding="utf-8").replace("['*.bak']", "['*.bak', '*.old']")
        self.remote_config.write_text(text, encoding="utf-8")
        self.apply()
        self.assertEqual(read_yaml(self.device)["games"], original["games"])
        self.assertEqual(load_config(self.config).games[0].filters["exclude"]["glob"], ["*.bak", "*.old"])

    def test_first_run_keeps_old_backups_history_and_ignores_interrupted_old_uploads(self):
        interrupted = self.local / "slot.sav.savesync.tmp"
        interrupted.write_bytes(b"partial-upload")
        self.apply()
        remote = self.snapshot(self.shared)
        with patch("sys.argv", ["run", "--config", str(self.config), "--dry-run"]), \
                patch("sync_my_saves.setup_logging", return_value=Mock()):
            self.assertEqual(main(), 0)
        self.assertEqual(self.snapshot(self.shared), remote)
        with patch("sys.argv", ["run", "--config", str(self.config)]), \
                patch("sync_my_saves.setup_logging", return_value=Mock()):
            self.assertEqual(main(), 0)
        self.assertFalse((self.shared / "bg3/slot.sav.savesync.tmp").exists())
        self.assertTrue(interrupted.exists())
        self.assertEqual((self.local / "slot.sav").read_bytes(), b"save-data")
        self.assertTrue((self.root / "data/backups/20000101_000000_000000/keep.sav").exists())
        self.assertTrue((self.config.parent / "history/config_20000101_000000_000000.yaml").exists())
        self.assertEqual(StateStore(self.state).load_paths(self.scope, "bg3"), {"slot.sav"})

    def test_repeat_migration_and_rollback_keep_originals(self):
        common, device = self.config.read_bytes(), self.device.read_bytes()
        self.apply()
        receipt = json.loads((self.config.parent / RECEIPT).read_text(encoding="utf-8"))
        backup = Path(receipt["backup"])
        self.assertEqual((backup / "config.yaml").read_bytes(), common)
        self.assertEqual((backup / "device.yaml").read_bytes(), device)
        self.apply()
        shutil.copy2(backup / "config.yaml", self.config)
        shutil.copy2(backup / "device.yaml", self.device)
        self.assertEqual(self.config.read_bytes(), common)
        self.assertEqual(self.device.read_bytes(), device)
        self.assertEqual((self.shared / "bg3/slot.sav").read_bytes(), b"save-data")

    def test_sftp_uses_saved_credentials_strict_host_check_and_never_writes(self):
        data = read_yaml(self.device)
        data["storage"]["mode"] = "sftp"
        data["paths"]["sftp_sync_root"] = "/saves"
        data["sftp"] = {"auth": {"type": "password", "password": "hidden-password",
                                   "allow_unknown_host": True}}
        protected = protect_secrets(data, self.config.parent)
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(protected, stream)
        config = load_config(self.config)
        StateStore(self.state).save_paths(game_state_scope(config, config.games[0]), "bg3", {"slot.sav"})
        before = self.snapshot(self.base)
        from core.local_transport import LocalTransport
        def shared(config, client, subdir=""):
            return LocalTransport(self.shared / subdir)
        def games(config, game, client):
            return LocalTransport(self.local), LocalTransport(self.shared / game.game_id)
        with patch("core.sftp_client.connect_sftp", return_value=(Mock(), Mock())) as connect, \
                patch("core.brand_migration.create_shared_transport", side_effect=shared), \
                patch("core.transport_factory.create_game_transports", side_effect=games):
            run_migration(self.config)
        self.assertEqual(connect.call_args.args[0]["auth"]["password"], "hidden-password")
        self.assertFalse(connect.call_args.args[0]["auth"]["allow_unknown_host"])
        self.assertNotIn("hidden-password", self.output.getvalue())
        self.assertEqual(self.snapshot(self.base), before)
        if os.name != "nt":
            secret_key = key_path(self.config.parent)
            ciphertext = self.device.read_bytes()
            key_bytes = secret_key.read_bytes()
            with patch("core.sftp_client.connect_sftp", return_value=(Mock(), Mock())), \
                    patch("core.brand_migration.create_shared_transport", side_effect=shared), \
                    patch("core.transport_factory.create_game_transports", side_effect=games):
                self.apply()
            self.assertEqual(secret_key.read_bytes(), key_bytes)
            self.assertEqual(read_yaml(self.device)["sftp"]["auth"], protected["sftp"]["auth"])

    def test_current_client_without_receipt_cannot_publish_to_migrated_server(self):
        self.config.write_bytes(self.remote_config.read_bytes())
        data = read_yaml(self.device)
        data["runtime"]["lock_file"] = ".syncmysaves.lock"
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(data, stream)
        with self.assertRaises(ConfigError):
            check_server_barrier(load_config(self.config), None)

    def test_pending_receipt_blocks_entrypoints_and_retry_can_finish(self):
        from core.credentials import write_private
        def fail_config(path, text):
            if path == self.config:
                raise OSError("disk full")
            write_private(path, text)
        with patch("core.brand_migration.write_private", side_effect=fail_config), self.assertRaises(OSError):
            self.apply()
        with self.assertRaisesRegex(ConfigError, "не завершён|переход с SaveSync"):
            ensure_connection_setup(self.config, allow_prompt=False)
        self.apply()
        self.assertEqual(json.loads((self.config.parent / RECEIPT).read_text())["status"], "complete")

    def test_real_sftp_transition_performs_no_remote_writes(self):
        from test_sftp_transport import sftp_session
        data = read_yaml(self.device)
        data["storage"]["mode"] = "sftp"
        data["paths"]["sftp_sync_root"] = "/"
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(data, stream)
        config = load_config(self.config)
        StateStore(self.state).save_paths(game_state_scope(config, config.games[0]), "bg3", {"slot.sav"})
        before = self.snapshot(self.shared)
        # Actual Paramiko protocol over a socket pair, with writes rejected.
        with sftp_session(self.shared, fail_writes=True) as sftp, \
                patch("core.sftp_client.connect_sftp", return_value=(Mock(), sftp)):
            self.apply()
        self.assertEqual(self.snapshot(self.shared), before)
        self.assertEqual(self.config.read_bytes(), self.remote_config.read_bytes())

    def test_relocation_preserves_namespace_ciphertext_key_and_source_installation(self):
        data = read_yaml(self.device)
        data["sftp"] = {"auth": {"password": "saved-password"}}
        protected = protect_secrets(data, self.config.parent)
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(protected, stream)
        previous = self.snapshot(self.root)
        relocated = self.base / "Новая папка SyncMySaves"
        shutil.copytree(self.root, relocated)
        with patch("core.layout.ROOT", relocated):
            config_path = relocated / "config/config.yaml"
            run_migration(config_path, apply=True)
            config = load_config(config_path)
            self.assertEqual(game_state_scope(config, config.games[0]), self.scope)
            self.assertEqual(config.section("sftp")["auth"]["password"], "saved-password")
            self.assertEqual(config.device_raw["sftp"]["auth"], protected["sftp"]["auth"])
            if os.name != "nt":
                self.assertEqual(key_path(config_path.parent).read_bytes(),
                                 (self.root / "data/state/secrets/ssh.key").read_bytes())
        self.assertEqual(self.snapshot(self.root), previous)

    def test_malformed_receipt_blocks_launch_and_preserves_retention_data(self):
        from core.brand_migration import protect_migration_archives
        self.apply()
        for value in ("[]", "not-json", '{"status":"pending"}'):
            (self.config.parent / RECEIPT).write_text(value)
            self.assertTrue(protect_migration_archives(self.config.parent))
            with self.assertRaisesRegex(ConfigError, "не завершён"):
                ensure_connection_setup(self.config, allow_prompt=False)

    def test_server_endpoint_change_is_rejected_before_local_writes(self):
        from core.local_transport import LocalTransport
        data = read_yaml(self.device)
        data["storage"]["mode"] = "sftp"
        data["paths"]["sftp_sync_root"] = "/"
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(data, stream)
        self.config.write_text(self.config.read_text(encoding="utf-8") + "sftp: {host: old-server}\n", encoding="utf-8")
        self.remote_config.write_text(self.remote_config.read_text(encoding="utf-8") + "sftp: {host: new-server}\n", encoding="utf-8")
        before = self.config.read_bytes(), self.device.read_bytes()
        with patch("core.sftp_client.connect_sftp", return_value=(Mock(), Mock())), \
                patch("core.brand_migration.create_shared_transport", side_effect=lambda c, s, subdir="": LocalTransport(self.shared / subdir)):
            with self.assertRaisesRegex(ConfigError, "адрес или корень"):
                self.apply()
        self.assertEqual((self.config.read_bytes(), self.device.read_bytes()), before)

    def test_legacy_os_lock_blocks_new_name_and_new_owner_blocks_legacy(self):
        old, new = self.root / "data/.savesync.lock", self.root / "data/.syncmysaves.lock"
        with SingleInstanceLock(old):
            with self.assertRaises(SyncMySavesError):
                with SingleInstanceLock(new):
                    self.fail("new client ignored legacy lock")
        with SingleInstanceLock(new):
            with self.assertRaises(SyncMySavesError):
                with SingleInstanceLock(old):
                    self.fail("legacy client ignored compatibility lock")

    def test_missing_encryption_key_is_not_recreated(self):
        if os.name == "nt":
            self.skipTest("Linux local key")
        data = read_yaml(self.device)
        data["sftp"] = {"auth": {"password": "old-password"}}
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(protect_secrets(data, self.config.parent), stream)
        key = key_path(self.config.parent)
        key.unlink()
        with self.assertRaises(ConfigError):
            self.apply()
        self.assertFalse(key.exists())
        self.assertNotIn("old-password", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
