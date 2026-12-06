@echo off
rem Launch Atlas Music without a console window (pythonw from the project venv).
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo The Python environment .venv is missing. Create it and install requirements.txt first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "%~dp0run.py"
