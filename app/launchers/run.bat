@echo off
setlocal EnableExtensions
chcp 65001 >nul
call "%~dp0runtime.bat"
if errorlevel 1 goto :fail
"%SAVESYNC_PYTHON%" app\save_sync.py %*
set "SAVESYNC_EXIT=%errorlevel%"
if not "%SAVESYNC_EXIT%"=="0" pause
exit /b %SAVESYNC_EXIT%
:fail
pause
exit /b 1
