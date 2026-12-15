@echo off
setlocal
cd /d "%~dp0"
if exist "CC-Network.exe" (
  start "" "CC-Network.exe"
  exit /b 0
)
if exist "dist\CC-Network.exe" (
  start "" "dist\CC-Network.exe"
  exit /b 0
)
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv || goto :failed
)
set "PYTHONPATH=%CD%\src"
".venv\Scripts\python.exe" -c "import sys, tkinter; assert sys.version_info >= (3,11)" || goto :failed
".venv\Scripts\python.exe" -c "import httpx, cryptography, aioquic; assert int(cryptography.__version__.split('.')[0]) >= 43 and int(aioquic.__version__.split('.')[0]) >= 1" 2>nul || (
  choice /M "Install desktop dependencies from PyPI"
  if errorlevel 2 exit /b 1
  ".venv\Scripts\python.exe" -m pip install "httpx>=0.27,<1" "cryptography>=43" "aioquic>=1.0" || goto :failed
)
".venv\Scripts\python.exe" -m mycellm.cc_windows
if errorlevel 1 goto :failed
exit /b 0
:failed
echo Cannot start CC Network. See WINDOWS.md or use CC-Network.exe.
pause
exit /b 1
