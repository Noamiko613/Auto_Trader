@echo off
setlocal enabledelayedexpansion

echo =======================================================
echo     Auto_Trader Environment & Dependency Installer
echo =======================================================
echo.

where python >nul 2>nul
if %ERRORLEVEL% neq 0 (
    echo [ERROR] Python was not found in your PATH.
    echo Please install Python 3.10+ and make sure "Add Python to PATH" is checked.
    pause
    exit /b 1
)

echo [*] Creating virtual environment (.venv)...
if not exist ".venv" (
    python -m venv .venv
    echo [+] Created .venv virtual environment.
) else (
    echo [*] Virtual environment .venv already exists.
)

echo [*] Activating virtual environment...
call .venv\Scripts\activate.bat

echo [*] Upgrading pip, setuptools, wheel...
python -m pip install --upgrade pip setuptools wheel

echo [*] Installing dependencies from requirements.txt...
pip install -r requirements.txt

if not exist ".env" (
    if exist ".env.example" (
        copy .env.example .env >nul
        echo [!] Created .env from .env.example. Please update your API keys in .env.
    ) else (
        echo [!] Notice: Create .env with WEBULL_APP_KEY, WEBULL_APP_SECRET and WEBULL_ACCOUNT_ID.
    )
)

echo.
echo =======================================================
echo [+] Installation successfully completed!
echo.
echo First check your Webull connection (no orders):
echo     .venv\Scripts\python.exe run_futures_trader.py --probe
echo Then paper-trade on live data (window 1), and watch it (window 2):
echo     start_futures_trader.bat
echo     check_status.bat
echo =======================================================
pause
