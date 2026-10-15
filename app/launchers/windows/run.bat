@echo off
setlocal EnableExtensions
call "%~dp0app\launchers\runtime.bat"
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
