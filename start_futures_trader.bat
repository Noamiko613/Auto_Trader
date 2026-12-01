@echo off
rem Starts the Webull futures bot in its own window. Pass flags through, e.g.:
rem   start_futures_trader.bat --dry-run
echo Starting Webull futures bot...
if exist ".venv\Scripts\python.exe" (
    start "Futures Trader" cmd /k ".venv\Scripts\python.exe run_futures_trader.py %*"
) else (
    start "Futures Trader" cmd /k "python run_futures_trader.py %*"
)
echo Launched. Log: logs\futures_trader.log   Trades: logs\futures_trades.jsonl
