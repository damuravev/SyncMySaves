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
    echo Run install.bat or copy config.example.yaml to config.yaml.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" save_sync.py --config config.yaml %*
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] SaveSync finished with exit code %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
