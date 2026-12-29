@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv-vision\Scripts\python.exe" (
  echo Run setup_vision_env.cmd first.
  pause
  exit /b 1
)
".venv-vision\Scripts\python.exe" -m validation.single_watch_gate --gui
set "status=%errorlevel%"
if "%status%"=="0" (echo PASS: camera-only test.) else (echo FAIL: check the report or error above.)
pause
exit /b %status%
