@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

if exist "runtime\python\python.exe" goto launch
echo The bundled Python runtime is missing. Extract the complete Jinxuan project.
set "launch_status=1"
goto finish

:launch
"runtime\python\python.exe" -s -B -X utf8 -m research_app.local
set "launch_status=%errorlevel%"

:finish
popd
if not "%launch_status%"=="0" pause
exit /b %launch_status%
