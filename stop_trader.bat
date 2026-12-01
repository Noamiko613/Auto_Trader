@echo off
echo Stopping the Webull futures bot...
taskkill /FI "WINDOWTITLE eq Futures Trader*" /T /F
echo Stopped. Open positions are NOT closed by this script -- check Webull.
