# 双 MT5 方案（GC 空 + XAUUSD 多）

在同一台电脑上连接两个 MT5 终端：一个做 **GC**（做空腿），一个做 **XAUUSD**（做多腿），
不再使用 Gate 永续。

分支：`feature/dual-mt5-gc-xauusd`

---

## 1. 为什么要用子进程

官方 `MetaTrader5` Python 包是**进程级单例**：

> 一个 Python 进程只能连接一个 MT5 终端，第二次 `initialize()` 会踢掉先前的连接。

这是 MQL5 官方论坛与 StackOverflow 的一致结论，无法通过参数绕过。因此本方案采用
**主进程 + N 个 worker 子进程**：

```
主进程 (hedge.main)
  ├── 策略 / 风控 / 对账 / 下单决策 / SQLite
  ├── worker 子进程 A  ── stdin/stdout(JSON行) ── MT5 终端 A (GC)
  └── worker 子进程 B  ── stdin/stdout(JSON行) ── MT5 终端 B (XAUUSD)
```

- `src/hedge/adapters/mt5_worker.py` — worker 端，每个进程持有一个 `mt5.initialize()` 连接
- `src/hedge/adapters/remote_mt5.py` — 主进程端客户端，接口与本地 `Mt5Adapter` 对齐

主进程通过管道发 JSON 行请求，worker 回一行 JSON 响应。worker 的日志走 stderr，
不污染协议流。

---

## 2. 策略差异（与 Gate 方案相比）

| 维度 | Gate 方案 | 双 MT5 方案 |
|---|---|---|
| 腿 | Gate `XAU_USDT` 永续（空） | GC 期货（空） |
| 腿 | MT5 `XAUUSD`（多） | XAUUSD（多） |
| 价差 | `Gate_mark − MT5_mid` | `GC_mid − XAUUSD_mid` |
| 资金费率 | 年化 +7.33%（收益来源之一） | **无**（两条腿都是 MT5 合约） |
| 手续费 | Gate maker 返佣 −0.0075% | 无交易所手续费，成本只有两边点差 |
| 出场依据 | 价差收敛 **+** 费率累积 | **仅**价差收敛 |
| 方向 | 只做空永续 + 做多现货 | **只做空 GC + 买 XAUUSD**（同向，沿用原思路） |
| 预热数据 | `data/basis_15m_clean.json`（Gate 口径） | 用 `scripts/build_dual_seed.py` 从两个终端拉历史 bar 生成 `data/dual_basis_15m.json` 预热 |

> ⚠️ **口径警告**：`data/basis_15m_clean.json` 是 Gate 口径的历史基差，
> 与 `GC_mid − XAUUSD_mid` 完全不同，混用会让 z-score 基准彻底错乱。
> 双 MT5 方案默认 `signal.seed_path: ""`，不预热。

---

## 3. 部署步骤

### 3.1 准备两个终端

- 安装 **两份** MT5（不同目录），或一份用 `/portable` 方式并存
- **两个终端必须登录两个不同的账号**（风控会强制校验，相同账号直接拒绝开仓）
- 记录两个 `terminal64.exe` 的完整路径

### 3.2 探测品种代码

MT5 的 symbol 大小写敏感且带 broker 后缀，必须在真实终端里查：

```bat
python scripts\probe_symbols.py
```

它会列出两个终端里所有黄金相关品种，并给出推荐值。例如可能看到：

```
空腿（GC，做空用）推荐期货合约：
  GC1!  1手=100  最小0.01手 步进0.01  点差2
  → 填入 config: legs.short_leg.symbol: "GC1!"
```

只探某一条腿：

```bat
python scripts\probe_symbols.py --leg short
python scripts\probe_symbols.py --grep GC
```

### 3.3 改配置 `config/config.yaml`

```yaml
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "C:\\mt5_gc\\terminal64.exe"    # GC 终端
    symbol: "GC1!"                                  # ← 用 probe_symbols 的结果
    portable: true
  long_leg:
    terminal_path: "C:\\mt5_xauusd\\terminal64.exe"  # XAUUSD 终端
    symbol: "XAUUSD"
    portable: true
```

> `portable: true` —— 多终端共存时必须开启，否则 worker 可能连到已启动的另一个终端。

### 3.4 实盘前检查

```bat
python scripts\preflight.py
```

双 MT5 模式下的检查项：

1. 两个终端路径都已配置
2. 两腿 symbol 不同
3. 两个终端都启用 portable
4. 两个终端连接成功、规格可读、账户可读
5. 免息校验（`swap_long`）
6. **两个终端是不同账号**
7. 两腿报价可读，打印实时价差
8. 两腿持仓对等（无裸仓）
9. 企微 webhook
10. 数据库可写
11. kill switch 状态

### 3.5 启动

```bat
REM 先 paper 观察
python -m hedge.main --mode paper --config config\config.yaml

REM 只做初始化检查
python -m hedge.main --mode live --check

REM 实盘
python -m hedge.main --mode live
```

---

## 4. 开平仓逻辑

### 4.1 开仓（每份 tranche 是一个原子单元）

```
1. 意图落库（SQLite tranches 表，status=prepared）
2. 做多腿 XAUUSD 挂限价买单（挂在 ask）→ 等待成交
3. 做空腿 GC 挂限价卖单（挂在 bid）→ 等待成交
4. 任一腿失败 → 回滚已成交的那条腿 + 立即告警
```

**为什么先做多腿**：GC 合约流动性通常不如 XAUUSD，先建难成交的一腿更容易暴露。
先建 XAUUSD 多单后若 GC 腿失败，回滚掉多单，中间暴露的是「持有 XAUUSD 多头」——
金价上涨时反而盈利，风险显著低于反向。

### 4.2 平仓

```
1. 先平做空腿 GC（挂限价买单）
2. 再平做多腿 XAUUSD（挂限价卖单）
```

**为什么先平空腿**：GC 是我们认为偏贵的一腿，先消掉它；
中间暴露的是「持有 XAUUSD 多头」而非空头，避免金价继续上涨被逼空。

### 4.3 对账

每 `runtime.recon_interval_s` 秒执行一次，比对三方：

- 本地 SQLite（`positions.short_oz` / `positions.long_oz`）
- GC 终端实际空头持仓
- XAUUSD 终端实际多头持仓

不一致时**以终端实际持仓为准**重建本地并告警。

额外检查**两腿对等性**：两腿持仓量不等 = 裸仓，会单独告警。

---

## 5. 风控

| 检查 | 说明 |
|---|---|
| kill switch | `STOP` 文件存在 → 只平不开 |
| 每日开仓次数 | `risk.max_daily_entries` |
| 账号一致性 | 两腿账号相同 → **critical**，拒绝开仓 |
| 保证金水位 | 任一腿 free margin 耗尽 → 拒绝开仓 |
| 浮亏监控 | 任一腿权益 < 余额一半 → 拒绝开仓 |
| 单腿裸露 | `execution.max_leg_exposure_ratio` |
| 总名义上限 | `sizing.hard_cap_notional_usd` |
| 报价对齐 | `legs.quote_align_tolerance_s`（默认 3s），超限冻结开仓 |

仓位规模 = 两腿 free margin 各自能承载的盎司数取小，再受硬上限约束：

```
short_oz = short_free_margin × leg_margin_util ÷ (price ÷ short_leverage)
long_oz  = long_free_margin  × leg_margin_util ÷ (price ÷ long_leverage)
oz       = min(short_oz, long_oz, hard_cap ÷ price)
```

---

## 6. 代码结构

```
src/hedge/
  adapters/
    mt5_worker.py      worker 子进程（每终端一个）
    remote_mt5.py      主进程端 MT5 客户端
    mt5_adapter.py     单进程本地适配器（Gate 方案仍在用）
    gate_adapter.py    Gate 适配器（保留，dual 模式不用）
  dual_pricing.py      双腿价差、报价对齐、仓位规模
  dual_strategy.py     双腿策略状态机
  dual_executor.py     双腿原子开平仓 + 回滚
  dual_risk.py         双腿风控
  dual_recon.py        双腿对账 + 裸仓检测
  dual_engine.py       双腿主引擎
scripts/
  probe_symbols.py     探测两个终端的黄金品种代码
  preflight.py         已支持双终端检查
tests/
  test_dual.py         价差 / 仓位 / 策略 单测
  test_dual_config.py  配置加载与 worker 协议 单测
  test_dual_engine.py  引擎端到端（用假 client，不碰真实终端）
```

原 Gate 方案的代码**全部保留**，`legs.mode` 切换即可：

- `legs.mode: "dual_mt5"` → 双 MT5
- `legs.mode: "gate_mt5"` → 原方案（Gate + 单 MT5）

---

## 7. 常见问题

### 7.1 `initialize 失败: Process create failed`

- 路径不对 → 用 `probe_symbols.py` 确认
- 两个终端互相抢 → 都要设 `portable: true`，且路径要指向各自的安装目录

### 7.2 两腿报价一直"未对齐"

- 两个 broker 的服务器时间偏移不同 → 各自独立估算（`RemoteMt5Client.clock`）
- 若是同一 broker 同类账户，偏移应一致
- 放宽容差：`legs.quote_align_tolerance_s`

### 7.3 z-score 一直不 ready

默认用 `data/dual_basis_15m.json` 预热（`signal.seed_path`），启动即满窗口。
若文件过期或两腿数据缺失导致窗口不满，重新生成：

```bat
python scripts\build_dual_seed.py --bars 320
```

它会从两个终端拉最近 15 分钟 bar，换算 UTC 对齐后写回预热文件。
两腿任一时区偏移不是 15 分钟的整倍数时会错位——正常 broker 都是整小时/半小时，无此问题。

### 7.4 一直不建仓

按顺序查：

1. `logs/hedge.log` 搜 `风控拒绝开仓` / `报价不可用`
2. `python scripts\report.py --days 1` 看 `z` 列
3. `python scripts\probe_symbols.py` 确认价差方向（GC 应略贵于 XAUUSD）
4. `signal.k_z` 是否过高

### 7.5 worker 子进程残留

正常情况下 `stop()` 会回收。若异常退出后残留：

```bat
taskkill /F /IM python.exe
```

---

## 8. 回退到 Gate 方案

```yaml
legs:
  mode: "gate_mt5"
```

同时把 `signal.seed_path` 改回 `"data/basis_15m_clean.json"`。
