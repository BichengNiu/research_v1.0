@echo off
setlocal
pushd "%~dp0" || exit /b 1

if exist ".venv\Scripts\python.exe" goto use_venv
py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 goto use_py
python -c "import sys" >nul 2>&1
if not errorlevel 1 goto use_python

echo Python 3 was not found. Install Python and the project dependencies first.
set "launch_status=1"
goto finish

:use_venv
".venv\Scripts\python.exe" -m research_app.local
goto collect_status

:use_py
py -3 -m research_app.local
goto collect_status

:use_python
python -m research_app.local

:collect_status
set "launch_status=%errorlevel%"

:finish
popd
if not "%launch_status%"=="0" pause
exit /b %launch_status%
