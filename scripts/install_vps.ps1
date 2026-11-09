"""GTC Windows VPS 一键部署脚本。

用法（在 VPS 上以管理员 PowerShell 运行）：
    powershell -ExecutionPolicy Bypass -File scripts/install_vps.ps1

步骤：检查 Python -> 建 venv -> 装依赖 -> 初始化配置 -> 规格探测 -> 注册服务
"""
param(
    [string]$ProjectDir = "D:\work_space\xauusd_xauusdt_hedge",
    [string]$PythonExe = "python",
    [string]$ServiceName = "xau-hedge",
    [string]$Mode = "live",
    [switch]$NoService
)

$ErrorActionPreference = "Stop"

function Write-Step($msg) {
    Write-Host ""
    Write-Host "=== $msg ===" -ForegroundColor Cyan
}

Write-Step "1/6 检查 Python"
try {
    $ver = & $PythonExe -c "import sys; print('%d.%d' % sys.version_info[:2])"
    Write-Host "  Python $ver"
    if ([version]$ver -lt [version]"3.10") {
        throw "需要 Python 3.10 以上，当前 $ver"
    }
} catch {
    Write-Host "  Python 不可用: $_" -ForegroundColor Red
    exit 1
}

Write-Step "2/6 创建虚拟环境"
Set-Location $ProjectDir
if (-not (Test-Path ".venv")) {
    & $PythonExe -m venv .venv
    Write-Host "  已创建 .venv"
} else {
    Write-Host "  .venv 已存在"
}
$VenvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"

Write-Step "3/6 安装依赖"
& $VenvPython -m pip install --upgrade pip --quiet
& $VenvPython -m pip install -r requirements.txt --quiet
& $VenvPython -c "import MetaTrader5, requests, pydantic, yaml; print('  依赖 OK')"

Write-Step "4/6 初始化配置"
if (-not (Test-Path "config\secrets.env")) {
    Copy-Item "config\secrets.env.example" "config\secrets.env"
    Write-Host "  已生成 config\secrets.env，请填入 Gate 密钥与企微 webhook"
} else {
    Write-Host "  config\secrets.env 已存在"
}
New-Item -ItemType Directory -Force -Path "data", "logs" | Out-Null

Write-Step "5/6 运行规格探测"
Write-Host "  确认 MT5 symbol 与 Gate 合约参数是否与设计文档一致"
& $VenvPython "scripts\probe_specs.py" --samples 5 --interval 2

if (-not $NoService) {
    Write-Step "6/6 注册 Windows 服务"
    $nssm = Get-Command nssm -ErrorAction SilentlyContinue
    if ($nssm) {
        & nssm install $ServiceName $VenvPython "scripts\run_service.py"
        & nssm set $ServiceName AppDirectory $ProjectDir
        & nssm set $ServiceName AppStdout "$ProjectDir\logs\service.out.log"
        & nssm set $ServiceName AppStderr "$ProjectDir\logs\service.err.log"
        & nssm set $ServiceName Start SERVICE_AUTO_START
        & nssm set $ServiceName AppExit Default Restart
        & nssm set $ServiceName AppRestartDelay 10000
        Write-Host "  服务已注册: $ServiceName"
        Write-Host "  启动: nssm start $ServiceName"
        Write-Host "  停止: nssm stop $ServiceName"
    } else {
        Write-Host "  未找到 nssm，改用计划任务方式"
        $cmd = "cd '$ProjectDir'; `$env:PYTHONIOENCODING='utf-8'; `$env:PYTHONPATH='$ProjectDir\src'; & '$VenvPython' -m hedge.main --mode $Mode"
        $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -Command `"$cmd`""
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -RunLevel Highest
        Register-ScheduledTask -TaskName $ServiceName -Action $action -Trigger $trigger -Principal $principal -Force | Out-Null
        Write-Host "  计划任务已注册: $ServiceName（开机自启）"
    }
} else {
    Write-Host "  跳过服务注册"
}

Write-Host ""
Write-Host "=========================================" -ForegroundColor Green
Write-Host "部署完成。部署后必做校验：" -ForegroundColor Green
Write-Host "========================================="
Write-Host "  1. MT5 终端已安装并手动登录过一次，且能看到 XAUUSD 行情"
Write-Host "     （symbol 名必须是大写 XAUUSD，小写 xauusd 查不到）"
Write-Host "  2. 编辑 config\secrets.env 填入 GATE_API_KEY / GATE_API_SECRET / WECOM_WEBHOOK"
Write-Host "  3. 修正 config\config.yaml 里的 mt5.terminal_path 为 VPS 实际路径"
Write-Host "  4. 防火墙放行出站 443（Gate）"
Write-Host "  5. 先跑 paper 模式观察: scripts\run.bat paper"
Write-Host "  6. 确认无误后改 live: scripts\run.bat live"