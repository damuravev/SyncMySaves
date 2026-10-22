from __future__ import annotations

import errno
import ctypes
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from ctypes import wintypes

from core.errors import SyncMySavesError
from core.layout import prepare_layout
from core.lock import LOCK_HEADER, SingleInstanceLock, _process_exists


class SingleInstanceLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / ".syncmysaves.lock"

    def test_active_lock_blocks_second_owner_without_changing_marker(self):
        with SingleInstanceLock(self.path) as owner:
            os.lseek(owner.fd, 0, os.SEEK_SET)
            content = os.read(owner.fd, 128)
            second = SingleInstanceLock(self.path)
            with self.assertRaisesRegex(SyncMySavesError, "уже запущен"):
                with second:
                    self.fail("A second owner acquired the lock")
            self.assertIsNone(second.fd)
            os.lseek(owner.fd, 0, os.SEEK_SET)
            self.assertEqual(os.read(owner.fd, 128), content)
        with SingleInstanceLock(self.path):
            pass

    def test_normal_exit_and_exception_allow_restarting_with_the_same_file(self):
        with self.assertRaises(RuntimeError):
            with SingleInstanceLock(self.path):
                raise RuntimeError("sync failed")
        self.assertTrue(self.path.exists())
        with SingleInstanceLock(self.path):
            pass
        with SingleInstanceLock(self.path):
            pass

    def test_crashed_legacy_and_empty_markers_do_not_block_startup(self):
        for content in (b"123456", b"", b"broken marker"):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                with patch("core.lock._process_exists", return_value=False):
                    with SingleInstanceLock(self.path) as owner:
                        os.lseek(owner.fd, 0, os.SEEK_SET)
                        self.assertTrue(os.read(owner.fd, 128).startswith(LOCK_HEADER))

    def test_running_legacy_owner_is_preserved(self):
        marker = str(os.getpid()).encode()
        self.path.write_bytes(marker)
        with self.assertRaisesRegex(SyncMySavesError, "предыдущая версия"):
            with SingleInstanceLock(self.path):
                pass
        self.assertEqual(self.path.read_bytes(), marker)

    def test_reused_pid_in_new_marker_does_not_block_startup(self):
        self.path.write_bytes(LOCK_HEADER + str(os.getpid()).encode() + b"\n")
        with SingleInstanceLock(self.path):
            pass

    def test_write_failure_releases_the_os_lock(self):
        with patch("core.lock.os.write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            with SingleInstanceLock(self.path):
                pass
        with SingleInstanceLock(self.path):
            pass

    def start_child(self, body: str):
        app = Path(__file__).resolve().parents[1]
        script = (
            "import sys, time, os\n"
            f"sys.path.insert(0, {str(app)!r})\n"
            "from pathlib import Path\nfrom core.lock import SingleInstanceLock\n"
            f"with SingleInstanceLock(Path({str(self.path)!r})):\n"
            "    print('locked', flush=True)\n" + body
        )
        child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()
            child.stderr.close()

        self.addCleanup(cleanup)
        self.assertEqual(child.stdout.readline().strip(), "locked")
        return child

    def test_another_process_blocks_startup_and_forced_termination_releases_lock(self):
        child = self.start_child("    time.sleep(60)\n")
        with self.assertRaisesRegex(SyncMySavesError, "уже запущен"):
            with SingleInstanceLock(self.path):
                pass
        child.terminate()
        child.wait(timeout=5)
        self.assertTrue(self.path.exists())
        with SingleInstanceLock(self.path):
            pass

    def test_abrupt_exit_releases_lock_without_running_exit_handler(self):
        child = self.start_child("    os._exit(17)\n")
        self.assertEqual(child.wait(timeout=5), 17)
        with SingleInstanceLock(self.path):
            pass

    def test_layout_recovers_stale_root_marker_and_preserves_active_owner(self):
        self.path = self.root / ".savesync.lock"
        config = self.root / "config.yaml"
        config.write_text("games: {}\n")
        self.path.write_text(str(os.getpid()))
        with self.assertRaises(SyncMySavesError):
            prepare_layout(self.root)
        self.assertTrue(config.exists())
        with patch("core.lock._process_exists", return_value=False):
            migrated = prepare_layout(self.root)
        self.assertTrue(migrated.exists())
        self.assertTrue(self.path.exists())

    def test_windows_uses_nonblocking_byte_lock_and_closes_failed_handle(self):
        fake_msvcrt = SimpleNamespace(LK_NBLCK=2, locking=Mock())
        with patch("core.lock.os.name", "nt"), patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
            with SingleInstanceLock(self.path) as lock:
                self.assertEqual(fake_msvcrt.locking.call_count, 2)
                fake_msvcrt.locking.assert_any_call(lock.fd, 2, 1)
        self.assertIsNone(lock.fd)
        fake_msvcrt.locking.side_effect = OSError(errno.EACCES, "locked")
        second = SingleInstanceLock(self.path)
        with patch("core.lock.os.name", "nt"), patch.dict(sys.modules, {"msvcrt": fake_msvcrt}), \
                self.assertRaises(SyncMySavesError):
            with second:
                pass
        self.assertIsNone(second.fd)

    def test_windows_legacy_pid_checks_never_send_a_signal(self):
        kernel32 = SimpleNamespace(OpenProcess=Mock(return_value=123),
                                   WaitForSingleObject=Mock(return_value=258), CloseHandle=Mock())
        with patch("core.lock.os.name", "nt"), patch("ctypes.WinDLL", return_value=kernel32, create=True), \
                patch("ctypes.get_last_error", return_value=87, create=True), patch("core.lock.os.kill") as kill:
            self.assertTrue(_process_exists(456))
            kernel32.CloseHandle.assert_called_once_with(123)
            kernel32.WaitForSingleObject.return_value = 0
            self.assertFalse(_process_exists(456))
            kernel32.OpenProcess.return_value = None
            self.assertFalse(_process_exists(456))
            with patch("ctypes.get_last_error", return_value=5, create=True):
                self.assertTrue(_process_exists(456))
            kill.assert_not_called()
