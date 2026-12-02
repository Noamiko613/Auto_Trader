@echo off
rem Live terminal dashboard for the futures bot (read-only). Ctrl+C to quit.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" check_status.py %*
) else (
    python check_status.py %*
)
