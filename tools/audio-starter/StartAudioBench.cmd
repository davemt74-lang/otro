@echo off
setlocal
set PYTHONDONTWRITEBYTECODE=1
if exist "%~dp0VP3AudioBench.exe" (
  "%~dp0VP3AudioBench.exe" %*
) else (
  py -3.12 -B "%~dp0bench.py" %*
)
if errorlevel 1 pause
endlocal
