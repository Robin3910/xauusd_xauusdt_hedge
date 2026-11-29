# xauusd_xauusdt_hedge

XAUUSD（MT5 现货多头腿） × XAU_USDT（Gate 永续空头腿）价差对冲套利系统。

**当前分支 `feature/dual-mt5-gc-xauusd` 新增了「双 MT5」方案**：
在同一台电脑上连接两个 MT5 终端，一个做 **GC**（做空腿），一个做 **XAUUSD**（做多腿），
**不再使用 Gate**。详见 [双 MT5 方案](docs/双MT5方案.md)。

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

## 双 MT5 方案要点

官方 `MetaTrader5` Python 包是**进程级单例**（一个进程只能连一个终端），
因此双终端方案必须用 **主进程 + 2 个 worker 子进程**：

```
主进程（策略/风控/对账/下单）
   ├── worker 子进程 A ──管道── MT5 终端 A（GC，做空）
   └── worker 子进程 B ──管道── MT5 终端 B（XAUUSD，做多）
```

与 Gate 方案的关键差异：

| 维度 | Gate 方案 | 双 MT5 方案 |
|---|---|---|
| 价差 | `Gate_mark − MT5_mid` | `GC_mid − XAUUSD_mid` |
| 资金费率 | 年化 +7.33%（收益来源） | **无** |
| 出场依据 | 价差收敛 + 费率累积 | 仅价差收敛 |
| 方向 | 空永续 + 多现货 | 空 GC + 多 XAUUSD（同向）|

快速上手：

```bat
REM 1. 探测两个终端里的黄金品种代码（GC 后缀因 broker 而异）
python scripts\probe_symbols.py

REM 2. 把上面的 symbol 和终端路径填进 config/config.yaml 的 legs 段

REM 3. 实盘前检查
python scripts\preflight.py

REM 4. 跑起来
python -m hedge.main --mode paper
```

## 文档

- [双 MT5 方案](docs/双MT5方案.md) — 新方案完整说明（部署、品种探测、开平仓逻辑、风控）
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
  config.yaml         主配置（策略、风控、执行、运行时、legs 双腿段）
  secrets.env         密钥（不进 git）
src/hedge/
  config.py clock.py pricing.py indicators.py sizing.py
  strategy.py funding.py risk.py executor.py recon.py
  storage.py monitor.py engine.py main.py
  dual_pricing.py dual_strategy.py dual_executor.py
  dual_risk.py dual_recon.py dual_engine.py
  adapters/  mt5_adapter.py gate_adapter.py
             mt5_worker.py remote_mt5.py
scripts/
  probe_specs.py preflight.py live_roundtrip.py
  probe_symbols.py
  backtest.py report.py install_vps.ps1 watchdog.bat run.bat
tests/                124 个单测
data/                 历史数据集 + 运行状态 SQLite
logs/                 运行日志
```

## 状态

**双 MT5 方案代码已完成**（分支 `feature/dual-mt5-gc-xauusd`）：
124 个单测通过，含 worker 协议、价差/仓位计算、策略状态机、
引擎端到端（假 client）、对账与裸仓检测。

待实机验证：需在真实电脑上填入两个 MT5 终端路径、
用 `scripts/probe_symbols.py` 确认 GC 品种代码，然后跑 `scripts/preflight.py`。

原 Gate 方案代码全部保留，`legs.mode` 切回 `"gate_mt5"` 即可。
