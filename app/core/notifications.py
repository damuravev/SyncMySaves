from __future__ import annotations

import os
import shutil
import subprocess
import sys


class NotificationManager:
    """Неблокирующие системные уведомления для Windows, Linux и macOS."""

    WINDOWS_TIMEOUT_MS = 8000

    def __init__(self, settings: dict, logger):
        self.settings = settings
        self.logger = logger

    def send(self, kind: str, title: str, message: str, *, force: bool = False) -> None:
        if not force and not bool(self.settings.get(kind, False)):
            return

        try:
            if sys.platform.startswith("win"):
                self._send_windows(title, message)
            elif sys.platform == "darwin":
                self._send_macos(title, message)
            else:
                self._send_linux(title, message)
        except Exception as exc:
            self.logger.warning("Не удалось запустить системное уведомление: %s", exc)

    def _send_windows(self, title: str, message: str) -> None:
        """Показывает проверенное tray-balloon уведомление через NotifyIcon.

        PowerShell запускается отдельным процессом и живёт несколько секунд,
        поэтому завершение SaveSync не уничтожает уведомление раньше времени.
        """
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            raise RuntimeError("PowerShell не найден")

        script = r'''
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$notify = New-Object System.Windows.Forms.NotifyIcon
try {
    $notify.Icon = [System.Drawing.SystemIcons]::Information
    $notify.BalloonTipTitle = $env:SAVESYNC_NOTIFICATION_TITLE
    $notify.BalloonTipText = $env:SAVESYNC_NOTIFICATION_MESSAGE
    $notify.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
    $notify.Visible = $true
    $notify.ShowBalloonTip([int]$env:SAVESYNC_NOTIFICATION_TIMEOUT_MS)
    Start-Sleep -Milliseconds ([int]$env:SAVESYNC_NOTIFICATION_KEEPALIVE_MS)
}
finally {
    $notify.Dispose()
}
'''
        env = os.environ.copy()
        env["SAVESYNC_NOTIFICATION_TITLE"] = str(title)
        env["SAVESYNC_NOTIFICATION_MESSAGE"] = str(message)
        env["SAVESYNC_NOTIFICATION_TIMEOUT_MS"] = str(self.WINDOWS_TIMEOUT_MS)
        env["SAVESYNC_NOTIFICATION_KEEPALIVE_MS"] = str(self.WINDOWS_TIMEOUT_MS + 1500)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = subprocess.Popen(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                script,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        self.logger.info("Запущено Windows-уведомление, pid=%s", process.pid)

    def _send_macos(self, title: str, message: str) -> None:
        script = "on run argv\n display notification (item 2 of argv) with title (item 1 of argv)\nend run"
        process = subprocess.Popen(
            ["osascript", "-e", script, str(title), str(message)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.logger.info("Запущено macOS-уведомление, pid=%s", process.pid)

    def _send_linux(self, title: str, message: str) -> None:
        notify_send = shutil.which("notify-send")
        if not notify_send:
            raise RuntimeError("notify-send не найден; установите пакет libnotify")

        process = subprocess.Popen(
            [notify_send, str(title), str(message)],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.logger.info("Запущено Linux-уведомление, pid=%s", process.pid)
