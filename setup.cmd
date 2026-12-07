@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "reader_python=%~dp0.venv\Scripts\python.exe"
if exist "%reader_python%" goto install
py -3 -c "import sys,struct; sys.exit(0 if sys.version_info >= (3,11) and struct.calcsize('P') == 8 else 1)" >nul 2>&1
if not errorlevel 1 goto create_py
python -c "import sys,struct; sys.exit(0 if sys.version_info >= (3,11) and struct.calcsize('P') == 8 else 1)" >nul 2>&1
if not errorlevel 1 goto create_python
echo Install 64-bit Python 3.11 or newer with Tcl/Tk support from python.org.
echo Enable the Python launcher or add Python to PATH, then run setup.cmd again.
goto failed

:create_py
py -3 -m venv "%~dp0.venv"
if errorlevel 1 goto failed
goto install

:create_python
python -m venv "%~dp0.venv"
if errorlevel 1 goto failed

:install
"%reader_python%" -c "import sys,struct; sys.exit(0 if sys.version_info >= (3,11) and struct.calcsize('P') == 8 else 1)" >nul 2>&1
if errorlevel 1 goto incompatible
"%reader_python%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt"
if errorlevel 1 goto failed
"%reader_python%" -X utf8 -B "%~dp0check_environment.py"
if errorlevel 1 goto failed
echo Setup complete. Double-click start.cmd to open Lumen Bilingual Reader.
if /i not "%~1"=="--no-pause" pause
popd
exit /b 0

:incompatible
echo The existing .venv is not a usable 64-bit Python 3.11+ environment.
echo Rename that .venv folder to keep a backup, then run setup.cmd with a supported Python.

:failed
echo Setup did not complete. Read the error above before trying again.
if /i not "%~1"=="--no-pause" pause
popd
exit /b 1
