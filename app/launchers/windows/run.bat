@echo off
setlocal EnableExtensions DisableDelayedExpansion
call "%~dp0app\launchers\runtime.bat"
if errorlevel 1 goto :fail
"%SAVESYNC_PYTHON%" "%SAVESYNC_ROOT%\app\save_sync.py" %*
set "SAVESYNC_EXIT=%errorlevel%"
if "%SAVESYNC_EXIT%"=="0" (
    echo.
    echo [SaveSync] This window will close in 5 seconds.
    timeout /t 5 /nobreak >nul
) else (
    pause
)
exit /b %SAVESYNC_EXIT%
:fail
pause
exit /b 1
