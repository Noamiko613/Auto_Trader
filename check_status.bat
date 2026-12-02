@echo off
rem ===================================================================
rem  Live dashboard for the futures bot - runs in THIS window and keeps
rem  refreshing (default every 15 s). Read-only: no Webull calls, no orders.
rem
rem    check_status.bat             refresh every 15 s
rem    check_status.bat --every 5   refresh every 5 s
rem    check_status.bat --once      print once and exit
rem
rem  Stop it: Ctrl+C or close the window. If it ever crashes it restarts.
rem ===================================================================
setlocal
cd /d "%~dp0"
title Futures Dashboard
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

:loop
"%PY%" check_status.py %*
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto done
if "%RC%"=="2" goto done
echo  Dashboard exited with code %RC%; restarting in 5 seconds (Ctrl+C to stop)...
timeout /t 5 /nobreak >nul
goto loop

:done
endlocal
