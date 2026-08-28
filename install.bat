@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo [SaveSync] Installing for Windows...

where py >nul 2>&1
if %errorlevel%==0 (
    set "PYTHON=py"
) else (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python was not found.
        echo Install Python 3.10 or newer and enable "Add Python to PATH".
        pause
        exit /b 1
    )
    set "PYTHON=python"
)

if not exist ".venv\Scripts\python.exe" (
    echo [SaveSync] Creating .venv...
    %PYTHON% -m venv .venv
    if errorlevel 1 goto :fail
) else (
    echo [SaveSync] Existing .venv found.
)

echo [SaveSync] Updating pip...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail

".venv\Scripts\python.exe" -m pip show pygame >nul 2>&1
if not errorlevel 1 (
    echo [SaveSync] Replacing legacy pygame with pygame-ce...
    ".venv\Scripts\python.exe" -m pip uninstall -y pygame
    if errorlevel 1 goto :fail
)

echo [SaveSync] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

if not exist "config.yaml" (
    copy /Y "config.example.yaml" "config.yaml" >nul
    echo [SaveSync] Created config.yaml from config.example.yaml.
    echo [SaveSync] Edit config.yaml before the first run.
)
if not exist "device.yaml" (
    copy /Y "device.windows.example.yaml" "device.yaml" >nul
    echo [SaveSync] Created local device.yaml for Windows.
)

echo.
echo [SaveSync] Installation completed successfully.
pause
exit /b 0

:fail
echo.
echo [ERROR] Installation failed.
pause
exit /b 1
