# xauusd_xauusdt_hedge

XAUUSD（MT5 现货多头腿） × XAU_USDT（Gate 永续空头腿）价差对冲套利系统。

- 运行环境：GTC 官方 Windows VPS（单机 Python + MT5 终端）
- MT5 腿：官方 `MetaTrader5` 包（IPC），symbol = `XAUUSD`，合约规格运行时读取
- Gate 腿：Gate API v4 USDT 本位永续 `XAU_USDT`，1 张 = 0.0001 盎司
- 方向：只做空永续 + 做多现货
- 入场：价差滚动 MA 偏离检测（z-score ≥ 2.0 + 绝对偏离双条件）
- 出场：价差收敛且净浮盈为正
- 持有：价差不回归则长期持有吃资金费率；不设价格止损
- 费率节点：UTC 00/04/08/12/16/20 前后 ±120s 禁止平仓（风控平仓除外）
- **全流程限价单（maker）**：Gate maker 返佣 −0.0075%，taker 成本 6.27 USD/盎司 > 日内基差波动 std 3.2 → taker 为负期望
- **MT5 实盘账号免息**，隔夜利息按 0 建模（运行时读 `swap_long` 校验，不匹配则告警不阻断）

## 文档

- [设计方案](docs/设计方案.md) — v1.3，含全部实测数据、回归检验、净收益验证
- [运维手册](docs/运维手册.md) — 日常操作、告警处置、故障排查
- [数据说明](data/README.md) — 已落盘的历史数据集

## 已核实的关键事实

| 项 | 值 |
|---|---|
| MT5 `XAUUSD` | 1 手 = 100 盎司，最小 0.01 手 = 1 盎司，点差 0.09 USD，保证金 4.12 USD/盎司 |
| MT5 隔夜利息 | 实盘账号 **0（免息）**；Demo 账号 −2.33 USD/盎司/年（运行时校验）|
| Gate `XAU_USDT` | 1 张 = 0.0001 盎司，size 必须整数，maker −0.0075% / taker +0.075% |
| Gate 资金费率 | 180 天累计 +3.61%，年化 +7.33%，最长连续负 96 小时 |
| 真实基差 | +5.69 USD/盎司（+0.14%），92.6% 为正，实时 std 0.185 |
| 均值回归 | z≥2.0 时 24h 回归 +2.21 USD/盎司，胜率 88%（8/9/10 三个月均稳健）|
| 净收益（maker）| 24h 持有 +4.87 USD/盎司，胜率 95%；7 天 +12.98，胜率 100% |

## 快速开始

```bat
REM 1. 装依赖
pip install -r requirements.txt

REM 2. 填密钥
copy config\secrets.env.example config\secrets.env

REM 3. 规格探测（核对与设计文档 §3 是否一致）
python scripts\probe_specs.py

REM 4. 实盘前检查（9 大项，全通过才能上 live）
python scripts\preflight.py

REM 5. 闭环测试（真实下单 1 盎司，先 dry-run）
python scripts\live_roundtrip.py --dry-run
python scripts\live_roundtrip.py --oz 1 --yes

REM 6. 跑起来
scripts\run.bat paper     REM 先观察
scripts\run.bat live      REM 再实盘
```

## 目录结构

```
config/
  config.yaml         主配置（策略、风控、执行、运行时）
  secrets.env         密钥（不进 git）
src/hedge/
  config.py clock.py pricing.py indicators.py sizing.py
  strategy.py funding.py risk.py executor.py recon.py
  storage.py monitor.py engine.py main.py
  adapters/  mt5_adapter.py gate_adapter.py
scripts/
  probe_specs.py preflight.py live_roundtrip.py
  backtest.py report.py install_vps.ps1 watchdog.bat run.bat
tests/                65 个单测
data/                 历史数据集 + 运行状态 SQLite
logs/                 运行日志
```

## 状态

**实盘代码已完成**：65 个单测通过，paper 模式实跑验证通过（报价对齐偏差 1.0s，基差 +6.1~+6.8，样本持续落库）。

待 P4 小额实盘：需填入 Gate API 凭证与企业微信 webhook。
