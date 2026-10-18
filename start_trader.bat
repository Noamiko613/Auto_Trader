@echo off
echo Starting Auto_Trader Background Daemon...
if exist ".venv\Scripts\activate.bat" (
    start "Auto_Trader Daemon" cmd /k "call .venv\Scripts\activate.bat && python run_live_trader.py"
) else (
    start "Auto_Trader Daemon" cmd /k "python run_live_trader.py"
)
echo Daemon launched in new window! Check logs at logs\live_trader.log or run 'python check_status.py'.
