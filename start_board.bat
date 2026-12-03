@echo off
rem Start the dispatch board: local AI (Bonsai) + the web board, kept running by launcher.py.
rem Double-click this file, or let the "TaisongBoard" scheduled task run it at login
rem (tools\register_autostart.ps1). Close the window or press Ctrl+C to stop everything.
rem This file is ASCII on purpose: cmd.exe mis-parses UTF-8 text on a Traditional Chinese Windows.
setlocal EnableExtensions
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto missing_venv

".venv\Scripts\python.exe" launcher.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo The launcher stopped with exit code %RC%. See logs\launcher.log
  pause
)
exit /b %RC%

:missing_venv
echo .venv\Scripts\python.exe not found in %CD% 1>&2
echo Create it first: python -m venv .venv , then .venv\Scripts\pip install -r requirements.txt 1>&2
pause
exit /b 1
