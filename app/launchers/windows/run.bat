@echo off
setlocal EnableExtensions DisableDelayedExpansion
call "%~dp0app\launchers\runtime.bat"
if errorlevel 1 goto :fail
"%SYNCMYSAVES_PYTHON%" "%SYNCMYSAVES_ROOT%\app\sync_my_saves.py" %*
set "SYNCMYSAVES_EXIT=%errorlevel%"
"%SYNCMYSAVES_PYTHON%" "%SYNCMYSAVES_ROOT%\app\console_settings.py" %* >nul 2>&1
if "%errorlevel%"=="10" exit /b %SYNCMYSAVES_EXIT%
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%SYNCMYSAVES_ROOT%\app\launchers\console.ps1" -Code %SYNCMYSAVES_EXIT%
exit /b %SYNCMYSAVES_EXIT%
:fail
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\launchers\console.ps1" -Code 1
exit /b 1
