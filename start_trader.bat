@echo off
echo Starting Auto_Trader Background Daemon...
start "Auto_Trader Daemon" cmd /k "python run_live_trader.py"
echo Daemon launched in new window! Check logs at logs\live_trader.log or run 'python check_status.py'.
