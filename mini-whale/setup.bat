@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
if not exist .venv\Scripts\python.exe (
  echo Python 3.10+ is required: https://www.python.org/downloads/
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo Install failed.
  pause
  exit /b 1
)
if not exist .env copy .env.example .env >nul
echo Setup done. Fill in TG_API_ID and TG_API_HASH, then run collect.bat
notepad .env
