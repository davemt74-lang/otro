@echo off
setlocal
set PYTHONDONTWRITEBYTECODE=1
if exist "%~dp0VP3AudioFlash.exe" (
  "%~dp0VP3AudioFlash.exe" %*
) else (
  py -3.12 -B "%~dp0flash.py" %*
)
if errorlevel 1 pause
endlocal
