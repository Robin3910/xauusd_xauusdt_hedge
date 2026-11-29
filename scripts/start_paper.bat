@echo off
REM ============================================================
REM Start paper mode as a detached background process.
REM The engine writes its own log (logs\hedge.log); stdout goes to nul
REM to avoid redirect handle conflicts with the engine's FileHandler.
REM ============================================================
start /b cmd /c "cd /d C:\Users\Administrator\Desktop\xauusd_xauusdt_hedge && python scripts\run_service.py --mode paper > nul 2>&1"
echo paper engine started (background). Check: tasklist ^| findstr python
