@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "PYLAUNCHER_ALLOW_INSTALL="
cd /d "%~dp0..\.."

where py >nul 2>&1
if not errorlevel 1 goto :use_py
where python >nul 2>&1
if not errorlevel 1 goto :use_python
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "app\launchers\console.ps1" -Action python_missing
goto :fail

:use_py
py app\install_runtime.py --platform windows
if errorlevel 1 goto :fail
goto :done

:use_python
python app\install_runtime.py --platform windows
if errorlevel 1 goto :fail

:done
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "app\launchers\console.ps1" -Code 0
exit /b 0

:fail
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "app\launchers\console.ps1" -Action install_failed
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "app\launchers\console.ps1" -Code 1
exit /b 1
