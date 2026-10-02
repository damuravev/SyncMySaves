@echo off
setlocal EnableExtensions
chcp 65001 >nul
call "%~dp0runtime.bat"
if errorlevel 1 goto :fail
"%SAVESYNC_PYTHON%" app\save_sync.py %*
set "SAVESYNC_EXIT=%errorlevel%"
if "%SAVESYNC_EXIT%"=="0" (
    echo.
    echo [SaveSync] Окно закроется через 5 секунд.
    timeout /t 5 /nobreak >nul
) else (
    pause
)
exit /b %SAVESYNC_EXIT%
:fail
pause
exit /b 1
