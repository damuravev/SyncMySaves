@echo off
setlocal EnableExtensions
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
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

".venv\Scripts\python.exe" gamemode_ui.py
exit /b %errorlevel%
