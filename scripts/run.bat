@echo off
REM ============================================================
REM XAU 对冲系统启动脚本（Windows）
REM 用法： run.bat [live|paper]
REM ============================================================
setlocal

cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONPATH=%~dp0src

MODE=%1
if "%MODE%"=="" set MODE=paper

echo 启动模式: %MODE%
python -m hedge.main --mode %MODE%
if errorlevel 1 (
    echo.
    echo 退出码 %errorlevel%
    pause
)
endlocal
