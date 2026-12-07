@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "reader_python=%~dp0.venv\Scripts\python.exe"
set "reader_pythonw=%~dp0.venv\Scripts\pythonw.exe"
if exist "%reader_python%" goto check
set "reader_python=%~dp0runtime\python.exe"
set "reader_pythonw=%~dp0runtime\pythonw.exe"
if not exist "%reader_python%" goto missing
if exist "%~dp0runtime\tcl\tcl8.6" set "TCL_LIBRARY=%~dp0runtime\tcl\tcl8.6"
if exist "%~dp0runtime\tcl\tk8.6" set "TK_LIBRARY=%~dp0runtime\tcl\tk8.6"

:check
"%reader_python%" -X utf8 -B "%~dp0check_environment.py"
if errorlevel 1 goto failed
if /i "%~1"=="--check" goto success
if not exist "%reader_pythonw%" goto console
start "" "%reader_pythonw%" -X utf8 -B "%~dp0reader.py" %*
if errorlevel 1 goto failed
goto success

:console
"%reader_python%" -X utf8 -B "%~dp0reader.py" %*
if errorlevel 1 goto failed
goto success

:missing
echo Python environment not found. Run setup.cmd first.

:failed
if /i not "%~1"=="--check" pause
popd
exit /b 1

:success
popd
exit /b 0
