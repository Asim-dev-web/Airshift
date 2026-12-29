@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    py -3 -m venv .venv || goto failed
)
".venv\Scripts\python.exe" -c "import pyautogui, pywinauto, PIL, websockets, webrtcvad, sounddevice" >nul 2>&1
if errorlevel 1 (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto failed
)
call "Build Studio.cmd" || goto failed
start "" ".venv\Airshift.exe" || goto failed
exit /b 0
:failed
echo Airshift could not start. See the error above.
pause
exit /b 1
