@echo off
call "%~dp0app\installers\windows.bat" %*
exit /b %errorlevel%
