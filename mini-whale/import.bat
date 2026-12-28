@echo off
chcp 65001 >nul
set PYTHONUTF8=1
if "%~1"=="" (
  echo Drag result.json onto this file.
  pause
  exit /b 1
)
"%~dp0.venv\Scripts\python.exe" "%~dp0main.py" import "%~1"
pause
