@echo off
title Auto_Trader Live Monitor
if exist ".venv\Scripts\activate.bat" (
    call .venv\Scripts\activate.bat && python check_status.py
) else (
    python check_status.py
)
