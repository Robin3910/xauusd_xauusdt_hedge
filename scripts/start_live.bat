@echo off
REM ============================================================
REM Start LIVE mode as a detached background process.
REM The engine writes its own log (logs\hedge.log); stdout goes to nul.
REM WARNING: this places REAL orders when entry signals fire.
REM ============================================================
start /b cmd /c "cd /d C:\Users\Administrator\Desktop\xauusd_xauusdt_hedge && python scripts\run_service.py --mode live > nul 2>&1"
echo live engine started (background). Check: tasklist ^| findstr python
