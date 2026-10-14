@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0..\.."

echo [SaveSync] Installing for Windows...

where py >nul 2>&1
if %errorlevel%==0 (
    set "SAVESYNC_INSTALL_PYTHON=py"
) else (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python was not found.
        echo Install Python 3.10 or newer and enable "Add Python to PATH".
        pause
        exit /b 1
    )
    set "SAVESYNC_INSTALL_PYTHON=python"
)

if not exist "app\.venv\Scripts\python.exe" (
    echo [SaveSync] Creating app\.venv...
    %SAVESYNC_INSTALL_PYTHON% -m venv app\.venv
    if errorlevel 1 goto :fail
) else (
    echo [SaveSync] Existing app\.venv found.
)

echo [SaveSync] Updating pip...
"app\.venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail

"app\.venv\Scripts\python.exe" -m pip show pygame >nul 2>&1
if not errorlevel 1 (
    echo [SaveSync] Replacing legacy pygame with pygame-ce...
    "app\.venv\Scripts\python.exe" -m pip uninstall -y pygame
    if errorlevel 1 goto :fail
)

echo [SaveSync] Installing dependencies...
"app\.venv\Scripts\python.exe" -m pip install -r app\requirements.txt
if errorlevel 1 goto :fail

"app\.venv\Scripts\python.exe" app\setup_layout.py --platform windows
if errorlevel 1 goto :fail

echo.
echo [SaveSync] Installation completed successfully.
pause
exit /b 0

:fail
echo.
echo [ERROR] Installation failed.
pause
exit /b 1
