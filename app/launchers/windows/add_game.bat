@echo off
setlocal EnableExtensions
chcp 65001 >nul
call "%~dp0app\launchers\runtime.bat"
if errorlevel 1 goto :fail
"%SAVESYNC_PYTHON%" app\add_game.py %*
set "SAVESYNC_EXIT=%errorlevel%"
pause
exit /b %SAVESYNC_EXIT%
:fail
pause
exit /b 1
