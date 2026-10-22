@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "SYNCMYSAVES_ROOT=%~dp0..\.."
cd /d "%SYNCMYSAVES_ROOT%"
set "SYNCMYSAVES_ROOT=%CD%"
set "SYNCMYSAVES_PYTHON=%CD%\app\.venv\Scripts\python.exe"
if not exist "%SYNCMYSAVES_PYTHON%" (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0console.ps1" -Action runtime_missing
    exit /b 1
)
exit /b 0
