@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
call "%~dp0app\launchers\runtime.bat"
if errorlevel 1 goto :fail
"%SYNCMYSAVES_PYTHON%" "%SYNCMYSAVES_ROOT%\app\manage_games.py" %*
set "SYNCMYSAVES_EXIT=%errorlevel%"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%SYNCMYSAVES_ROOT%\app\launchers\console.ps1" -Code %SYNCMYSAVES_EXIT%
exit /b %SYNCMYSAVES_EXIT%
:fail
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\launchers\console.ps1" -Code 1
exit /b 1
