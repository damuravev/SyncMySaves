@echo off
rem Пользовательский launcher Windows: синхронизирует только общий config.yaml,
rem не запуская синхронизацию сохранений игр.
setlocal EnableExtensions
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment was not found. Run install.bat first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" save_sync.py --config config.yaml --config-sync-only %*
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" pause
exit /b %EXIT_CODE%
