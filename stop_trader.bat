@echo off
rem Asks the running futures bot to stop (it checks every few seconds).
rem Open positions are NOT closed by this -- the bot flattens by itself at the
rem session close; if you stop it mid-trade, check Webull.
cd /d "%~dp0"
if not exist logs mkdir logs
type nul > "logs\STOP"
echo Stop requested (logs\STOP). The bot window will stop within about 10 seconds.
echo Open positions are NOT closed by this script -- check Webull if it was in a trade.
