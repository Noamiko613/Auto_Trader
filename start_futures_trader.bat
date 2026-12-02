@echo off
rem ===================================================================
rem  Webull futures bot - runs in THIS window and keeps itself alive.
rem
rem    start_futures_trader.bat           PAPER trading (default, no real orders)
rem    start_futures_trader.bat --live    LIVE trading (real MNQ orders)
rem
rem  Paper options: --paper-equity 25000 (start balance of a new paper
rem  account), --paper-reset (start the paper account over).
rem
rem  Stop it: Ctrl+C in this window, close the window, or run stop_trader.bat.
rem  If the bot crashes it restarts after 30 seconds. At night, on weekends
rem  and on market holidays it sleeps and makes no Webull calls.
rem ===================================================================
setlocal
cd /d "%~dp0"
title Futures Trader
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

set "MODE=PAPER"
echo %* | findstr /i /c:"--live" >nul && set "MODE=LIVE"
echo.
if "%MODE%"=="LIVE" (
    echo  ***************************************************************
    echo  ***  LIVE MODE - REAL ORDERS WITH REAL MONEY ON WEBULL       ***
    echo  ***  Close this window within 10 seconds to cancel.         ***
    echo  ***************************************************************
    timeout /t 10
) else (
    echo  PAPER MODE - real Webull market data, simulated fills, no orders.
    echo  Paper account: logs\paper_account.json    Add --live for real orders.
)
echo.
if exist "logs\STOP" del "logs\STOP"

:loop
"%PY%" run_futures_trader.py %*
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto done
if "%RC%"=="2" goto done
if "%RC%"=="3" goto done
if exist "logs\STOP" goto done
echo.
echo  [%date% %time%] Bot exited with code %RC%. Restarting in 30 seconds (Ctrl+C to stop)...
timeout /t 30 /nobreak >nul
if exist "logs\STOP" goto done
goto loop

:done
if exist "logs\STOP" del "logs\STOP"
echo.
echo  Futures bot stopped (exit code %RC%).
endlocal
