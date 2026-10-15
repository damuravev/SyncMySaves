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
echo [ERROR] Python was not found.
echo Install standard Python 3.14 from https://www.python.org/downloads/windows/
echo Then open install.bat again.
goto :fail

:use_py
py app\install_runtime.py --platform windows
if errorlevel 1 goto :fail
goto :done

:use_python
python app\install_runtime.py --platform windows
if errorlevel 1 goto :fail

:done
pause
exit /b 0

:fail
echo [ERROR] Installation did not complete. See the message above.
pause
exit /b 1
