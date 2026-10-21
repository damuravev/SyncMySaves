from __future__ import annotations

import io
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr

from core.layout import ROOT
from core.logger import RussianFormatter, setup_logging


class ConsoleCompletionTests(unittest.TestCase):
    def test_closed_input_still_waits_five_seconds_and_uses_russian(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "success.sh"
            target.write_text("exit 0\n", encoding="utf-8")
            if os.name == "nt":
                command = ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                           "-File", str(ROOT / "app/launchers/console.ps1"), "-Code", "0"]
            else:
                command = ["bash", str(ROOT / "app/launchers/terminal_wrapper.sh"), str(target)]
            started = time.monotonic()
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                    encoding="utf-8", timeout=12)
            self.assertGreaterEqual(time.monotonic() - started, 4.5)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Готово. Окно закроется автоматически через 5 секунд.", result.stdout)
            self.assertNotIn("This window", result.stdout)

    @unittest.skipIf(os.name == "nt", "Linux terminal entrypoint")
    def test_existing_terminal_gets_one_completion_prompt_and_enter_preserves_exit_status(self):
        import pty
        import select

        with tempfile.TemporaryDirectory(prefix="save sync console ") as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "app/launchers", root / "app/launchers")
            python = root / "app/.venv/bin/python"
            python.parent.mkdir(parents=True)
            for code in (0, 23):
                with self.subTest(code=code):
                    python.write_text("#!/bin/sh\nprintf 'target-ran\\n'\nprintf '%s\\n' \"$@\"\n"
                                      f"exit {code}\n", encoding="utf-8")
                    python.chmod(0o755)
                    master, slave = pty.openpty()
                    process = subprocess.Popen(
                        ["bash", str(root / "app/launchers/launch.sh"), "sync", "with spaces"],
                        stdin=slave, stdout=slave, stderr=slave,
                        env={**os.environ, "SAVESYNC_TERMINAL": ""})
                    os.close(slave)
                    output = b""
                    prompt = ("чтобы закрыть сейчас" if code == 0 else "чтобы закрыть окно").encode()
                    try:
                        deadline = time.monotonic() + 5
                        while prompt not in output and time.monotonic() < deadline:
                            if select.select([master], [], [], 0.1)[0]:
                                try:
                                    output += os.read(master, 65536)
                                except OSError:
                                    break
                        self.assertIn(prompt, output, output.decode("utf-8", errors="replace"))
                        started = time.monotonic()
                        os.write(master, b"\n")
                        self.assertEqual(process.wait(timeout=3), code)
                        self.assertLess(time.monotonic() - started, 3)
                        text = output.decode("utf-8")
                        self.assertEqual(text.count("target-ran"), 1)
                        self.assertEqual(text.count("[SaveSync]"), 1)
                        self.assertIn("with spaces", text)
                        self.assertIn("5 секунд" if code == 0 else "код 23", text)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait()
                        os.close(master)


class RussianOutputTests(unittest.TestCase):
    def test_log_file_and_console_have_russian_levels_without_mutating_records(self):
        record = logging.LogRecord("test", logging.WARNING, "example.py", 1, "Проверка", (), None)
        self.assertEqual(RussianFormatter("%(levelname)s | %(message)s").format(record),
                         "Предупреждение | Проверка")
        self.assertEqual(record.levelname, "WARNING")
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()) as console:
            logger = setup_logging(Path(tmp), "DEBUG", 10000, 1, 14)
            try:
                logger.info("Проверка информации")
                logger.error("Проверка ошибки")
                text = (Path(tmp) / "savesync.log").read_text(encoding="utf-8")
                for output in (text, console.getvalue()):
                    self.assertIn("| Информация |", output)
                    self.assertIn("| Ошибка |", output)
                    self.assertNotIn("| INFO |", output)
                    self.assertNotIn("| ERROR |", output)
            finally:
                for handler in logger.handlers[:]:
                    logger.removeHandler(handler)
                    handler.close()

    def test_installer_help_and_argument_errors_are_russian_without_dependencies(self):
        for arguments, expected in ((["--help"], "Показать справку и выйти"),
                                    (["--platform"], "необходимо указать значение"),
                                    (["--platform", "invalid"], "недопустимое значение"),
                                    (["--platform", "linux", "--unknown"], "неизвестные параметры")):
            with self.subTest(arguments=arguments):
                result = subprocess.run([sys.executable, "-S", str(ROOT / "app/install_runtime.py"), *arguments],
                                        capture_output=True, encoding="utf-8", timeout=10)
                self.assertEqual(result.returncode, 0 if arguments == ["--help"] else 2)
                output = result.stdout + result.stderr
                self.assertIn("Запуск:", output)
                self.assertIn(expected, output)
                self.assertNotIn("usage:", output)
                self.assertNotIn("show this help", output)


if __name__ == "__main__":
    unittest.main()
