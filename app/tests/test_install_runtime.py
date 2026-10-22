from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import install_runtime


def python_info(minor, **overrides):
    return {"version": [3, minor], "release": "final", "implementation": "cpython",
            "free_threaded": False, **overrides}


class RuntimeSelectionTests(unittest.TestCase):
    def test_315_default_falls_back_to_a_supported_installed_python(self):
        current, compatible = ["python-default-3.15"], ["py", "-3.14"]
        with patch("install_runtime.candidates", return_value=iter([current, compatible])), \
                patch("install_runtime.probe", side_effect=[python_info(15), python_info(14)]):
            self.assertEqual(install_runtime.select_python(Path("/nonexistent/syncmysaves/python")),
                             (compatible, False))

    def test_windows_launcher_checks_specific_versions_before_its_default(self):
        with patch("install_runtime.os", SimpleNamespace(name="nt")), \
                patch("install_runtime.shutil.which", side_effect=lambda name: "C:/Python/py.exe" if name == "py" else None):
            commands = list(install_runtime.candidates())
        self.assertEqual(commands[0], ["C:/Python/py.exe", "-3.14"])
        self.assertEqual(commands[1], ["C:/Python/py.exe", "-3.13"])

    def test_working_environment_is_reused_despite_newer_system_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python"
            python.write_text("existing")
            with patch("install_runtime.probe", return_value=python_info(13)), \
                    patch("install_runtime.candidates") as search:
                self.assertEqual(install_runtime.select_python(python), ([str(python)], True))
            search.assert_not_called()

    def test_partial_environment_without_pip_is_rebuilt_with_a_system_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python"
            python.write_text("partial")
            with patch("install_runtime.candidates", return_value=iter([[str(python)], ["python3.14"]])), \
                    patch("install_runtime.probe", side_effect=[python_info(14, has_pip=False), python_info(14)]):
                self.assertEqual(install_runtime.select_python(python), (["python3.14"], False))

    def test_future_prerelease_and_alternative_runtimes_are_rejected(self):
        for info in (python_info(15), python_info(16), python_info(9), python_info(14, release="candidate"),
                     python_info(14, free_threaded=True), python_info(10, implementation="pypy")):
            with self.subTest(info=info):
                self.assertFalse(install_runtime.supported(info))
        for minor in (10, 11, 12, 13, 14):
            self.assertTrue(install_runtime.supported(python_info(minor)))

    def test_probe_does_not_allow_launcher_to_install_global_python(self):
        output = '{"version": [3, 14], "release": "final", "implementation": "cpython"}'
        with patch("install_runtime.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=output)) as run, \
                patch.dict("install_runtime.os.environ", {"PYLAUNCHER_ALLOW_INSTALL": "1"}):
            self.assertTrue(install_runtime.supported(install_runtime.probe(["py", "-3.14"])))
        env = run.call_args.kwargs["env"]
        self.assertNotIn("PYLAUNCHER_ALLOW_INSTALL", env)
        self.assertEqual(env["PYTHON_MANAGER_AUTOMATIC_INSTALL"], "false")


class RuntimeInstallationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="save sync runtime ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.python = self.root / "app/.venv/bin/python"
        self.python.parent.mkdir(parents=True)
        self.python.write_text("original 3.15 environment")
        self.config = self.root / "config/device.yaml"
        self.config.parent.mkdir()
        self.config.write_text("# private settings\nsftp: {auth: {password: keep-me}}\n")
        root = patch("install_runtime.ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)

    def test_unsupported_only_installation_stops_before_pip_or_changes(self):
        before = self.config.read_bytes()
        with patch("install_runtime.candidates", return_value=iter([["python3.15"]])), \
                patch("install_runtime.probe", return_value=python_info(15)), \
                patch("install_runtime.run_checked") as run:
            with self.assertRaisesRegex(install_runtime.InstallError, "3.10-3.14"):
                install_runtime.install("linux")
        run.assert_not_called()
        self.assertEqual(self.python.read_text(), "original 3.15 environment")
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse((self.root / "app/.runtime-backups").exists())

    def install_with_failure(self, fail):
        calls = []

        def action(command, message):
            command = [str(part) for part in command]
            calls.append(command)
            if "venv" in command:
                self.python.parent.mkdir(parents=True)
                self.python.write_text("new 3.14 environment")
            if fail and "--only-binary=:all:" in command:
                raise install_runtime.InstallError("no dependency wheels")

        with patch("install_runtime.select_python", return_value=(["python3.14"], False)), \
                patch("install_runtime.run_checked", side_effect=action), \
                patch("install_runtime.subprocess.run", return_value=SimpleNamespace(returncode=1)), \
                redirect_stdout(io.StringIO()):
            if fail:
                with self.assertRaisesRegex(install_runtime.InstallError, "no dependency wheels"):
                    install_runtime.install("linux")
            else:
                install_runtime.install("linux")
        return calls

    def test_incompatible_environment_is_preserved_and_replaced(self):
        before = self.config.read_bytes()
        calls = self.install_with_failure(False)
        self.assertEqual(self.python.read_text(), "new 3.14 environment")
        backups = list((self.root / "app/.runtime-backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "bin/python").read_text(), "original 3.15 environment")
        self.assertTrue(any("--only-binary=:all:" in command for command in calls))
        self.assertEqual(self.config.read_bytes(), before)

    def test_dependency_failure_restores_previous_environment_and_settings(self):
        before = self.config.read_bytes()
        self.install_with_failure(True)
        self.assertEqual(self.python.read_text(), "original 3.15 environment")
        self.assertEqual(self.config.read_bytes(), before)
        backups = list((self.root / "app/.runtime-backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "bin/python").read_text(), "new 3.14 environment")


if __name__ == "__main__":
    unittest.main()
