"""Standard-library-only bootstrap: choose Python before importing dependencies."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent.parent
SUPPORTED_MINORS = (14, 13, 12, 11, 10)
PROBE = (
    "import importlib.util,json,sys,sysconfig; print(json.dumps({"
    "'version':list(sys.version_info[:2]),'release':sys.version_info.releaselevel,"
    "'implementation':sys.implementation.name,"
    "'has_pip':importlib.util.find_spec('pip') is not None,"
    "'free_threaded':bool(sysconfig.get_config_var('Py_GIL_DISABLED'))}))"
)


class InstallError(Exception):
    pass


def probe(command):
    # Enumerating installed runtimes must not install a global Python silently.
    env = dict(os.environ)
    env.pop("PYLAUNCHER_ALLOW_INSTALL", None)
    env["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false"
    try:
        result = subprocess.run([*command, "-c", PROBE], capture_output=True,
                                text=True, timeout=10, env=env)
        if result.returncode == 0:
            return json.loads(result.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def supported(info):
    return (isinstance(info, dict) and info.get("version") in [[3, n] for n in SUPPORTED_MINORS]
            and info.get("release") == "final" and info.get("implementation") == "cpython"
            and not info.get("free_threaded", False))


def candidates():
    if os.name == "nt":
        launcher = shutil.which("py")
        if launcher:
            for minor in SUPPORTED_MINORS:
                yield [launcher, "-3.%s" % minor]
    yield [sys.executable]
    for name in ["python3.%s" % n for n in SUPPORTED_MINORS] + ["python3", "python"]:
        path = shutil.which(name)
        if path:
            yield [path]


def select_python(environment_python):
    existing = probe([str(environment_python)]) if environment_python.is_file() else None
    if supported(existing) and existing.get("has_pip", True):
        return [str(environment_python)], True
    seen = set()
    for command in candidates():
        if len(command) == 1 and Path(command[0]).absolute() == environment_python.absolute():
            continue
        identity = tuple(command)
        if identity in seen:
            continue
        seen.add(identity)
        info = probe(command)
        if supported(info):
            return command, False
    raise InstallError(
        "SaveSync needs standard CPython 3.10-3.14. Python 3.14 is recommended.\n"
        "Python 3.15 and newer are not supported by this installer yet.\n"
        "Install Python 3.14 alongside your current Python, then open install again.\n"
        "Windows downloads: https://www.python.org/downloads/windows/\n"
        "Linux: install python3.14 and its venv package using your distribution.\n"
        "Your settings and saves have not been changed."
    )


def run_checked(command, message):
    result = subprocess.run([str(part) for part in command], cwd=ROOT)
    if result.returncode:
        raise InstallError(message)


def keep_environment(environment, label):
    backups = ROOT / "app" / ".runtime-backups"
    backups.mkdir(exist_ok=True)
    target = backups / (datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "-" + label)
    environment.rename(target)
    return target


def install(platform):
    environment = ROOT / "app" / ".venv"
    python = environment / ("Scripts/python.exe" if platform == "windows" else "bin/python")
    command, reuse = select_python(python)
    previous = None
    try:
        if not reuse:
            if environment.exists():
                previous = keep_environment(environment, "previous")
                print("[SaveSync] Previous environment saved: %s" % previous, flush=True)
            print("[SaveSync] Creating an environment with a compatible Python...", flush=True)
            run_checked([*command, "-m", "venv", environment],
                        "Cannot create the Python environment. Check that the venv module is installed.")
        print("[SaveSync] Updating pip...", flush=True)
        run_checked([python, "-m", "pip", "install", "--upgrade", "pip"],
                    "Cannot update pip. Check the internet connection and repeat installation.")
        # Legacy pygame and pygame-ce both provide the same import package.
        if subprocess.run([str(python), "-m", "pip", "show", "pygame"], cwd=ROOT,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            run_checked([python, "-m", "pip", "uninstall", "-y", "pygame"],
                        "Cannot remove legacy pygame. Close SaveSync and repeat installation.")
        print("[SaveSync] Installing ready-made dependency packages...", flush=True)
        run_checked([python, "-m", "pip", "install", "--only-binary=:all:", "-r", "app/requirements.txt"],
                    "Cannot install dependency wheels. Check the error above and your internet connection.\n"
                    "Use standard 64-bit Python 3.14 if no package exists for your Python or architecture.\n"
                    "Settings and saves have not been replaced.")
        run_checked([python, "app/setup_layout.py", "--platform", platform],
                    "Cannot prepare SaveSync files. Check the error above and repeat installation.")
    except (InstallError, OSError, KeyboardInterrupt):
        if previous is not None:
            if environment.exists():
                keep_environment(environment, "failed")
            previous.rename(environment)
            print("[SaveSync] Previous environment restored.", flush=True)
        raise
    print("[SaveSync] Installation completed successfully.", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", choices=("windows", "linux", "steamos"), required=True)
    args = parser.parse_args()
    try:
        install(args.platform)
    except (InstallError, OSError) as exc:
        print("[ERROR] %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[SaveSync] Installation cancelled.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
