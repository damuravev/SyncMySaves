from __future__ import annotations

from copy import deepcopy
import os
import base64
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from core.config import load_config
from core.connection_setup import ensure_connection_setup
from core.credentials import (key_path, migrate_credentials, protect_secrets,
                              restore_secrets, PlaintextSecret, SECRET_PREFIX)
from core.errors import ConfigError
from core.sftp_client import connect_sftp
from core.yaml_edit import read_yaml, save_config


class CredentialTests(unittest.TestCase):
    def test_private_writer_preserves_authoritative_yaml_line_endings(self):
        from core.credentials import write_private
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.yaml"
            for text in ("# comment\r\ngames: {}\r\n", "# comment\ngames: {}\n"):
                write_private(path, text)
                self.assertEqual(path.read_bytes(), text.encode("utf-8"))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.common = self.root / "config.yaml"
        self.device = self.root / "device.yaml"
        self.common.write_text("sftp: {host: server, username: player}\ngames: {}\n", encoding="utf-8")
        self.data = {"runtime": {"platform": "linux"}, "storage": {"mode": "sftp"},
                     "paths": {"sftp_sync_root": "/saves"},
                     "setup": {"configured": True},
                     "sftp": {"auth": {"type": "password", "password": "пароль-secret",
                                       "passphrase": "key-phrase", "allow_unknown_host": False}}}

    def test_round_trip_stores_only_ciphertext_and_connects_with_plaintext(self):
        original = deepcopy(self.data)
        save_config(self.device, self.data, filter_hints=False)
        self.assertEqual(self.data, original)
        text = self.device.read_text(encoding="utf-8")
        self.assertNotIn("пароль-secret", text)
        self.assertNotIn("key-phrase", text)
        config = load_config(self.common)
        self.assertIsInstance(config.device_raw["sftp"]["auth"]["password"], str)
        self.assertNotIn("encrypted:", text)
        self.assertNotIn("fernet", text)
        self.assertNotIn("dpapi", text)
        self.assertEqual(config.section("sftp")["auth"], self.data["sftp"]["auth"])
        with patch("core.sftp_client.paramiko.SSHClient") as client, \
                patch("core.sftp_client.paramiko.SFTPClient.from_transport"), \
                patch("core.sftp_client.socket.create_connection"):
            connect_sftp(config.section("sftp"), Mock())
        self.assertEqual(client.return_value.connect.call_args.kwargs["password"], "пароль-secret")
        # Saving an already protected profile keeps its ciphertext stable.
        save_config(self.device, read_yaml(self.device), filter_hints=False)
        self.assertEqual(self.device.read_text(encoding="utf-8"), text)

    def test_migration_covers_legacy_common_device_history_and_backups(self):
        legacy = ("# user comment\nsftp:\n  auth:\n    type: password\n"
                  "    password: old-password # keep this comment\n    passphrase: old-phrase\n")
        history = self.root / "history"
        history.mkdir()
        candidates = [self.common, self.device, history / "device_20261001_100000_000000.yaml",
                      history / "config.yaml_20261001_100000_000000.bak",
                      self.common.with_name("config.yaml.bak"),
                      self.device.with_name("device.yaml.syncmysaves.bak")]
        for path in candidates:
            path.write_text(legacy, encoding="utf-8")
            os.utime(path, ns=(1000000000000, 2000000000000))
        migrate_credentials(self.common, self.device)
        for path in candidates:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("old-password", text)
            self.assertNotIn("old-phrase", text)
            self.assertIn("# user comment", text)
            self.assertIn("# keep this comment", text)
            self.assertEqual(path.stat().st_mtime_ns, 2000000000000)
            self.assertEqual(restore_secrets(read_yaml(path), self.root)["sftp"]["auth"]["password"], "old-password")
        before = {p: p.read_bytes() for p in candidates}
        migrate_credentials(self.common, self.device)
        self.assertEqual({p: p.read_bytes() for p in candidates}, before)

    def test_existing_configured_profile_is_migrated_without_prompts(self):
        from core.yaml_edit import editor
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(self.data, stream)
        with patch("builtins.input", side_effect=AssertionError("Unexpected prompt")):
            ensure_connection_setup(self.common, allow_prompt=False)
        self.assertNotIn("пароль-secret", self.device.read_text(encoding="utf-8"))
        self.assertEqual(load_config(self.common).section("sftp")["auth"]["password"], "пароль-secret")

    def test_new_archives_never_contain_old_plaintext(self):
        self.device.write_text("sftp: {auth: {password: old-password, passphrase: old-phrase}}\n", encoding="utf-8")
        save_config(self.device, self.data, filter_hints=False)
        archives = list((self.root / "history").iterdir())
        self.assertEqual(len(archives), 1)
        text = archives[0].read_text(encoding="utf-8")
        self.assertNotIn("old-password", text)
        self.assertNotIn("old-phrase", text)
        self.assertEqual(restore_secrets(read_yaml(archives[0]), self.root)["sftp"]["auth"]["password"], "old-password")

    def test_tampering_or_unknown_format_fails_without_exposing_secrets(self):
        protected = protect_secrets(self.data, self.root)
        for change in ({"encrypted": "unknown", "value": "пароль-secret"},
                       SECRET_PREFIX + "corrupted", SECRET_PREFIX + base64.b64encode(b"\x03unknown").decode()):
            damaged = deepcopy(protected)
            damaged["sftp"]["auth"]["password"] = change
            with self.assertRaises(ConfigError) as raised:
                restore_secrets(damaged, self.root)
            self.assertNotIn("пароль-secret", str(raised.exception))
            self.assertIn("manage_games", str(raised.exception))

    def test_external_device_config_uses_its_own_key_directory(self):
        elsewhere = self.root / "other"
        elsewhere.mkdir()
        external = elsewhere / "custom-device.yaml"
        save_config(external, self.data, filter_hints=False)
        config = load_config(self.common, external)
        self.assertEqual(config.section("sftp")["auth"]["password"], "пароль-secret")

    def test_storage_failure_does_not_save_plaintext_or_replace_profile(self):
        self.device.write_text("# keep me\n", encoding="utf-8")
        with patch("core.yaml_edit.protect_secrets", side_effect=ConfigError("storage unavailable")):
            with self.assertRaises(ConfigError):
                save_config(self.device, self.data, filter_hints=False)
        self.assertEqual(self.device.read_text(encoding="utf-8"), "# keep me\n")
        self.assertFalse((self.root / "history").exists())
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_null_secrets_need_no_key(self):
        data = {"sftp": {"auth": {"password": None, "passphrase": None}}}
        self.assertEqual(protect_secrets(data, self.root), data)
        self.assertFalse(key_path(self.root).exists())

    def test_old_encrypted_mapping_is_migrated_without_changing_the_key_or_ciphertext(self):
        protected = protect_secrets(self.data, self.root)
        old = deepcopy(protected)
        for field in ("password", "passphrase"):
            payload = base64.b64decode(protected["sftp"]["auth"][field][len(SECRET_PREFIX):])
            old["sftp"]["auth"][field] = {
                "encrypted": "dpapi-v1" if payload[0] == 1 else "fernet-v1",
                "value": base64.b64encode(payload[1:]).decode() if payload[0] == 1 else payload[1:].decode(),
            }
        self.assertEqual(restore_secrets(old, self.root), self.data)
        save_config(self.device, old, filter_hints=False)
        self.assertEqual(read_yaml(self.device), protected)
        self.assertEqual(restore_secrets(read_yaml(self.device), self.root), self.data)
        # Startup migration also rewrites existing 1.4.9 files and history.
        from core.yaml_edit import editor
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(old, stream)
        os.utime(self.device, (1000, 1000))
        migrate_credentials(self.common, self.device)
        self.assertEqual(read_yaml(self.device), protected)
        self.assertEqual(self.device.stat().st_mtime, 1000)

    def test_password_can_contain_the_storage_prefix(self):
        data = {"sftp": {"auth": {"password": PlaintextSecret(SECRET_PREFIX + "my-actual-password")}}}
        protected = protect_secrets(data, self.root)
        restored = restore_secrets(protected, self.root)
        self.assertEqual(restored, data)
        self.assertEqual(restore_secrets(protect_secrets(restored, self.root), self.root), data)

    @unittest.skipIf(os.name == "nt", "Linux secret-file permissions")
    def test_fernet_key_is_private_and_missing_key_is_not_recreated(self):
        protected = protect_secrets(self.data, self.root)
        key = key_path(self.root)
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(key.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        key.unlink()
        with self.assertRaises(ConfigError):
            restore_secrets(protected, self.root)
        self.assertFalse(key.exists())

    @unittest.skipIf(os.name == "nt", "Linux local encryption key")
    def test_plaintext_backup_cannot_create_replacement_for_missing_profile_key(self):
        from core.config_history import archive_legacy_config_backups
        from core.yaml_edit import editor
        protected = protect_secrets(self.data, self.root)
        with self.device.open("w", encoding="utf-8") as stream:
            editor().dump(protected, stream)
        key = key_path(self.root)
        key.unlink()
        backup = self.common.with_name("config.yaml.savesync.bak")
        backup.write_text("sftp: {auth: {password: old-password}}\n")
        before = self.device.read_bytes(), backup.read_bytes()
        with self.assertRaisesRegex(ConfigError, "прежний ключ"):
            archive_legacy_config_backups(self.common)
        self.assertFalse(key.exists())
        self.assertEqual((self.device.read_bytes(), backup.read_bytes()), before)

    @unittest.skipIf(os.name == "nt", "Linux secret-file permissions")
    def test_world_readable_or_symlink_key_is_rejected(self):
        protected = protect_secrets(self.data, self.root)
        key = key_path(self.root)
        key.chmod(0o644)
        with self.assertRaises(ConfigError):
            restore_secrets(protected, self.root)
        key.chmod(0o600)
        saved = self.root / "saved.key"
        key.rename(saved)
        key.symlink_to(saved)
        with self.assertRaises(ConfigError):
            restore_secrets(protected, self.root)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_windows_dpapi_uses_no_local_key_file(self):
        protected = protect_secrets(self.data, self.root)
        self.assertTrue(protected["sftp"]["auth"]["password"].startswith(SECRET_PREFIX))
        self.assertEqual(restore_secrets(protected, self.root), self.data)
        self.assertFalse(key_path(self.root).exists())


if __name__ == "__main__":
    unittest.main()
