@echo off
cd /d "%~dp0"
echo Starting IBS mean-reversion trader (QQQ via TQQQ, 67%% of equity, PAPER)...
if exist ".venv\Scripts\activate.bat" (
    start "IBS Trader" cmd /k "call .venv\Scripts\activate.bat && python run_ibs_trader.py %*"
) else (
    start "IBS Trader" cmd /k "python run_ibs_trader.py %*"
)
echo Launched. Log: logs\ibs_trader.log
