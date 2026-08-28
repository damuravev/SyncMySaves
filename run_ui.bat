@echo off
setlocal EnableExtensions
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo [ERROR] Virtual environment was not found.
    echo Run install.bat first.
    pause
    exit /b 1
)

if not exist "config.yaml" (
    echo [ERROR] config.yaml was not found.
    pause
    exit /b 1
)

start "" /b wscript.exe //nologo "%~dp0run_ui.vbs"
exit /b 0
