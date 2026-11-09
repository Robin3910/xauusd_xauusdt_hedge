@echo off
REM 看门狗：检测引擎进程存活与行情新鲜度，异常则重启
REM 用 Windows 计划任务每 5 分钟执行一次
setlocal
cd /d "%~dp0\.."

set MODE=live

tasklist /FI "IMAGENAME eq python.exe" | find /I "python.exe" >nul
if errorlevel 1 (
    echo [%date% %time%] 引擎进程不存在，尝试重启
    start "" /MIN cmd /c "scripts\run.bat %MODE%" >> logs\watchdog.log 2>&1
    exit /b 1
)

python -c "import sqlite3,time,sys; c=sqlite3.connect('data/state.db'); r=c.execute('SELECT MAX(ts) FROM spread_samples').fetchone()[0]; sys.exit(0 if r and time.time()-r < 180 else 1)"
if errorlevel 1 (
    echo [%date% %time%] 价差样本超过 3 分钟未更新，引擎可能卡死
    taskkill /F /IM python.exe >nul 2>&1
    timeout /t 5 /nobreak >nul
    start "" /MIN cmd /c "scripts\run.bat %MODE%" >> logs\watchdog.log 2>&1
    exit /b 1
)

echo [%date% %time%] 引擎正常
exit /b 0