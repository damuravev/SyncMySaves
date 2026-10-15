@echo off
setlocal EnableExtensions DisableDelayedExpansion
call "%~dp0app\installers\windows.bat" %*
exit /b %errorlevel%
