@echo off
setlocal
set "START_SCRIPT=%~dp0start_weiling_manual.ps1"
if not exist "%START_SCRIPT%" set "START_SCRIPT=%~dp0scripts\start_weiling_manual.ps1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%START_SCRIPT%"
if errorlevel 1 pause
endlocal
