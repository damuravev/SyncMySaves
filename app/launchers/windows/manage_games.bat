@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
call "%~dp0app\launchers\runtime.bat"
if errorlevel 1 goto :fail
"%SAVESYNC_PYTHON%" "%SAVESYNC_ROOT%\app\manage_games.py" %*
set "SAVESYNC_EXIT=%errorlevel%"
pause
exit /b %SAVESYNC_EXIT%
:fail
pause
exit /b 1
