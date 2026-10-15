@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "SAVESYNC_ROOT=%~dp0..\.."
cd /d "%SAVESYNC_ROOT%"
set "SAVESYNC_ROOT=%CD%"
set "SAVESYNC_PYTHON=%CD%\app\.venv\Scripts\python.exe"
if not exist "%SAVESYNC_PYTHON%" (
    echo [SaveSync] Run install.bat in the main folder first.
    exit /b 1
)
exit /b 0
