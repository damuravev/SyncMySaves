@echo off
setlocal EnableExtensions DisableDelayedExpansion
call "%~dp0app\launchers\runtime.bat"
if errorlevel 1 goto :fail
"%SAVESYNC_PYTHON%" "%SAVESYNC_ROOT%\app\save_sync.py" %*
set "SAVESYNC_EXIT=%errorlevel%"
"%SAVESYNC_PYTHON%" "%SAVESYNC_ROOT%\app\console_settings.py" %* >nul 2>&1
if "%errorlevel%"=="10" exit /b %SAVESYNC_EXIT%
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%SAVESYNC_ROOT%\app\launchers\console.ps1" -Code %SAVESYNC_EXIT%
exit /b %SAVESYNC_EXIT%
:fail
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\launchers\console.ps1" -Code 1
exit /b 1
