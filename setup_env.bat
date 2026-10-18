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
        echo [!] Notice: Remember to copy your .env file containing ALPACA_API_KEY and DATABENTO_API_KEY.
    )
)

echo.
echo =======================================================
echo [+] Installation successfully completed!
echo.
echo To run the live trading daemon:
echo     start_trader.bat
echo.
echo To check status:
echo     python check_status.py
echo =======================================================
pause
