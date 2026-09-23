@echo off
call "%~dp0run.bat" --config-sync-only %*
exit /b %errorlevel%
