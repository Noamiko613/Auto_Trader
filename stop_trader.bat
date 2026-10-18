@echo off
echo Stopping Auto_Trader Live Daemon...
taskkill /FI "WINDOWTITLE eq Auto_Trader Daemon*" /T /F
echo Auto_Trader Daemon stopped.
