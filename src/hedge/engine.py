"""主引擎：采集线程 + 主循环 + 状态机驱动。

并发模型（关键）：
- MT5 的 IPC 调用是同步阻塞的，必须隔离在独立线程，否则终端卡顿会冻结整个系统
- Gate 是纯网络 IO，也在独立线程
- 两个采集线程只写快照，绝不触发交易
- 主循环是唯一决策者，下单走 Executor 的全局锁

时间对齐：MT5 tick.time 与 Gate 报价时间戳必须对齐（|Δt| <= tolerance），
否则视为报价陈旧，冻结开仓。
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .adapters.gate_adapter import GateAccount, GateAdapter, GateContractSpec, GateError
from .adapters.mt5_adapter import Mt5Account, Mt5Adapter, Mt5Spec
from .clock import now_ts
from .executor import Executor
from .funding import FundingManager
from .indicators import BarAggregator, RollingStats
from .pricing import Quote, QuoteAligner, build_quote
from .recon import Reconciler
from .risk import RiskManager
from .sizing import compute_target_oz, split_tranches
from .storage import Storage
from .strategy import PositionView, Signal, State, Strategy, StrategyConfigView

log = logging.getLogger(__name__)


@dataclass
class Snapshot:
    """采集线程写的共享快照。"""
    mt5_tick: Any = None
    mt5_utc_ts: int | None = None     # 已换算为 UTC 的 tick 时间戳
    mt5_ts_wall: float = 0.0
    gate_spec: GateContractSpec | None = None
    gate_ts_wall: float = 0.0
    order_book: dict | None = None
    error: str = ""


@dataclass
class EngineStats:
    loops: int = 0
    entries: int = 0
    exits: int = 0
    tranches_opened: int = 0
    rollbacks: int = 0
    recon_drift: int = 0
    funding_settlements: int = 0
    last_error: str = ""
    started_at: int = field(default_factory=now_ts)


class HedgeEngine:
    def __init__(self, cfg, mt5: Mt5Adapter, gate: GateAdapter, storage: Storage, notifier=None):
        self.cfg = cfg
        self.mt5 = mt5
        self.gate = gate
        self.storage = storage
        self.notifier = notifier

        self.snapshot = Snapshot()
        self._snap_lock = threading.Lock()

        self.mt5_spec: Mt5Spec | None = None
        self.gate_spec: GateContractSpec | None = None

        self.stats = EngineStats()
        self._stop = threading.Event()

        # 指标
        self.rolling = RollingStats(cfg.signal.window_bars)
        self.bars = BarAggregator(cfg.signal.bar_seconds)
        self._bars_ingested = 0

        self.aligner = QuoteAligner(
            tolerance_s=cfg.runtime.quote_align_tolerance_s,
            stale_s=cfg.risk.stale_tick_s,
        )
        self.funding = FundingManager(cfg)
        self.risk = RiskManager(cfg, cfg.root)
        self.strategy = Strategy(
            StrategyConfigView(
                k_z=cfg.signal.k_z,
                k_dev=cfg.signal.k_dev,
                s_exec_min=cfg.signal.s_exec_min,
                take_profit_usd=cfg.exit.take_profit_usd,
                take_profit_z=cfg.exit.take_profit_z,
                min_net_profit_usd=cfg.exit.min_net_profit_usd,
                allow_short_only=cfg.signal.allow_short_only,
                max_tranches=cfg.sizing.max_tranches,
            )
        )
        self.executor: Executor | None = None
        self.reconciler: Reconciler | None = None

        self._threads: list[threading.Thread] = []
        self._last_recon = 0.0
        self._last_funding_poll = 0.0
        self._last_equity = 0.0
        self._used_tranches = 0
        self._run_id = ""

    # ================ 启动 ================

    def _seed_rolling(self) -> None:
        """用历史基差 bar 预热滚动窗口，避免 50 小时冷启动。

        数据格式与 data/basis_15m_clean.json 一致：[{"t": ts, "b": s_signal}, ...]，
        b 的单位与实时 quote.s_signal 相同（USD/盎司）。只取当前 bar 之前的 bar，
        避免与实时聚合的 bar 重叠。
        """
        seed_path = self.cfg.signal.seed_path
        warmup_hours = self.cfg.signal.window_bars * self.cfg.signal.bar_seconds // 3600
        if not seed_path:
            log.info("未配置信号历史数据，指标窗口从零开始（约需 %d 小时预热）", warmup_hours)
            return
        p = self.cfg.abspath(seed_path)
        if not p.exists():
            log.warning("信号预热文件不存在: %s，窗口从零开始", p)
            return
        try:
            import json

            rows = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("信号预热文件解析失败: %s", e)
            return

        bar_sec = self.cfg.signal.bar_seconds
        cutoff = now_ts() // bar_sec * bar_sec
        vals: list[tuple[int, float]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            t, b = r.get("t"), r.get("b")
            if t is None or b is None or t >= cutoff:
                continue
            if isinstance(b, (int, float)) and math.isfinite(float(b)):
                vals.append((int(t), float(b)))
        if not vals:
            log.warning("信号预热文件无可用数据，窗口从零开始")
            return
        vals.sort(key=lambda x: x[0])
        taken = vals[-self.cfg.signal.window_bars:]
        for _, b in taken:
            self.rolling.add(b)
        log.info(
            "指标预热：加载 %d 根历史 bar（%s ~ %s UTC），窗口 %d/%d",
            len(taken),
            time.strftime("%m-%d %H:%M", time.gmtime(taken[0][0])),
            time.strftime("%m-%d %H:%M", time.gmtime(taken[-1][0])),
            len(self.rolling),
            self.cfg.signal.window_bars,
        )

    def start(self) -> bool:
        log.info("=== 启动 XAU 对冲引擎（mode=%s）===", self.cfg.mode)

        # 连接 MT5
        if not self.mt5.connect():
            log.error("MT5 连接失败，退出")
            return False
        self.mt5_spec = self.mt5.load_spec()
        if self.mt5_spec is None:
            log.error("无法读取 MT5 合约规格，退出")
            return False
        ok, detail = self.mt5.check_swap_expectation()
        if not ok:
            log.warning("免息校验不通过：%s", detail)
            if self.notifier:
                self.notifier.warn("MT5 免息校验不通过", detail)
        else:
            log.info("免息校验：%s", detail)

        # 连接 Gate
        try:
            self.gate_spec = self.gate.get_contract()
        except GateError as e:
            log.error("Gate 合约信息获取失败: %s", e)
            return False
        log.info(
            "Gate %s: 1张=%.6f盎司 size整数=%s maker=%.5f%% taker=%.5f%% 结算间隔=%ds",
            self.gate_spec.name, self.gate_spec.quanto_multiplier,
            not self.gate_spec.enable_decimal,
            self.gate_spec.maker_fee_rate * 100, self.gate_spec.taker_fee_rate * 100,
            self.gate_spec.funding_interval,
        )

        self.funding.update_schedule(self.gate_spec)
        self._seed_rolling()
        self.executor = Executor(
            self.cfg, self.gate, self.mt5, self.storage,
            self.gate_spec, self.mt5_spec, self.funding, self.notifier,
        )
        self.reconciler = Reconciler(
            self.cfg, self.gate, self.mt5, self.storage, self.mt5_spec,
            self.gate_spec.quanto_multiplier, self.notifier,
        )

        # 设置 Gate 杠杆（cross = 全仓：leverage=0 + cross_leverage_limit）
        self.gate.set_leverage(
            self.cfg.sizing.gate_leverage,
            cross=self.cfg.gate.margin_mode == "cross",
        )

        # 恢复未确认订单
        pending = self.executor.recover_pending()
        if pending:
            log.warning("恢复 %d 条未确认 tranche", len(pending))

        # 初始对账
        res = self.reconciler.run()
        log.info("初始对账：%s", "一致" if res.ok else res.message)

        # 恢复策略状态：重启前已有双边持仓则直接进入 HOLDING，
        # 否则策略从 FLAT 起步会在下个信号重复建仓、且永远不走出场逻辑
        local = self.storage.get_position()
        gate_oz = float(local.get("gate_oz", 0.0))
        mt5_oz = float(local.get("mt5_oz", 0.0))
        if gate_oz > 0 and mt5_oz > 0:
            self.strategy.on_position_opened()
            log.info("检测到已有持仓 Gate %.2fOZ / MT5 %.2fOZ，策略状态恢复为 HOLDING",
                     gate_oz, mt5_oz)

        # 启动采集线程
        self._spawn(self._mt5_loop, "mt5-poll")
        self._spawn(self._gate_loop, "gate-poll")

        log.info("引擎已启动，主循环间隔 %.1fs", self.cfg.runtime.loop_interval_s)
        if self.notifier:
            self.notifier.info(
                "对冲系统启动",
                f"模式：{self.cfg.mode}\n"
                f"品种：MT5 {self.mt5_spec.symbol} / Gate {self.gate_spec.name}\n"
                f"基差：{(self.gate_spec.mark_price - 0):.2f}\n"
                f"参数：k_z={self.cfg.signal.k_z} 窗口={self.cfg.signal.window_bars}bar\n"
                f"仓位上限：{self.cfg.sizing.hard_cap_notional_usd} USD\n"
                f"Gate 杠杆：{self.cfg.sizing.gate_leverage}x",
            )
        return True

    def _spawn(self, fn, name: str) -> None:
        t = threading.Thread(target=fn, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        log.info("停止引擎...")
        self._stop.set()
        time.sleep(0.5)
        self.mt5.disconnect()

    # ================ 采集线程 ================

    def _mt5_loop(self) -> None:
        while not self._stop.is_set():
            try:
                tick, utc_ts = self.mt5.tick_utc()
                if tick is not None:
                    with self._snap_lock:
                        self.snapshot.mt5_tick = tick
                        self.snapshot.mt5_utc_ts = utc_ts
                        self.snapshot.mt5_ts_wall = time.time()
            except Exception as e:
                log.warning("MT5 采集异常: %s", e)
                with self._snap_lock:
                    self.snapshot.error = f"mt5: {e}"
            self._stop.wait(self.cfg.runtime.mt5_poll_s)

    def _gate_loop(self) -> None:
        while not self._stop.is_set():
            try:
                spec = self.gate.get_contract()
                ob = self.gate.get_order_book(limit=10)
                with self._snap_lock:
                    self.snapshot.gate_spec = spec
                    self.snapshot.order_book = ob
                    self.snapshot.gate_ts_wall = time.time()
                if spec:
                    self.gate_spec = spec
                    self.funding.update_schedule(spec)
            except Exception as e:
                log.warning("Gate 采集异常: %s", e)
                with self._snap_lock:
                    self.snapshot.error = f"gate: {e}"
            self._stop.wait(self.cfg.runtime.gate_poll_s)

    # ================ 主循环 ================

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:
                log.exception("主循环异常: %s", e)
                self.stats.last_error = str(e)
            self._stop.wait(self.cfg.runtime.loop_interval_s)

    def tick(self) -> None:
        self.stats.loops += 1
        with self._snap_lock:
            snap = Snapshot(
                mt5_tick=self.snapshot.mt5_tick,
                mt5_utc_ts=self.snapshot.mt5_utc_ts,
                mt5_ts_wall=self.snapshot.mt5_ts_wall,
                gate_spec=self.snapshot.gate_spec,
                gate_ts_wall=self.snapshot.gate_ts_wall,
                order_book=self.snapshot.order_book,
                error=self.snapshot.error,
            )

        if snap.mt5_tick is None or snap.gate_spec is None:
            return

        # 时间对齐：MT5 tick 已换算为 UTC；Gate 用本地采集时刻
        mt5_ts = snap.mt5_utc_ts if snap.mt5_utc_ts is not None else snap.mt5_tick.ts
        gate_ts = int(snap.gate_ts_wall)
        quality = self.aligner.check(mt5_ts, gate_ts, now_ts())
        if not quality.ok:
            log.debug("报价不可用: %s", quality.reason)
            return

        quote = build_quote(snap.mt5_tick, snap.gate_spec, gate_ts, snap.order_book)

        # 更新指标（bar 聚合）
        self.bars.add("s_signal", now_ts(), quote.s_signal)
        self.bars.tick()
        # 完成的 bar 灌入 rolling。用独立计数器，rolling 满了 len 不再增长
        while self._bars_ingested < len(self.bars.completed):
            ts, val = self.bars.completed[self._bars_ingested]
            self.rolling.add(val)
            self._bars_ingested += 1
        state = self.rolling.state(quote.s_signal)

        sig = Signal(
            z=state.z, dev=state.dev, s_signal=quote.s_signal, s_exec=quote.s_exec,
            ma=state.ma, std=state.std, ready=state.ready,
        )

        # 落盘价差样本（每 10 秒一次，避免频繁写）
        if self.stats.loops % 10 == 0:
            self.storage.add_spread(
                now_ts(), quote.s_signal, quote.s_exec, quote.mt5_mid,
                quote.gate_mark, sig.z, sig.ma, sig.std,
            )

        # 定期任务
        self._periodic(quote)

        # 状态机
        pos = self._position_view(quote)
        if self.strategy.state == State.FLAT:
            d = self.strategy.check_entry(sig)
            if d.action == "enter":
                self._try_open(quote, sig)
        elif self.strategy.state == State.HOLDING:
            d = self.strategy.check_exit(sig, pos)
            if d.action == "exit":
                self._try_close(quote, d.reason)
            else:
                d2 = self.strategy.check_add(sig, pos, self._used_tranches)
                if d2.action == "add":
                    self._try_open(quote, sig, is_add=True)

    # ================ 周期任务 ================

    def _periodic(self, quote: Quote) -> None:
        now = time.time()

        # 对账
        if self.reconciler and now - self._last_recon >= self.cfg.runtime.recon_interval_s:
            self._last_recon = now
            res = self.reconciler.run()
            if not res.ok and res.has_drift:
                self.stats.recon_drift += 1

        # 资金费率
        if self.gate_spec and now - self._last_funding_poll >= self.cfg.runtime.funding_poll_s:
            self._last_funding_poll = now
            try:
                positions = self.gate.get_positions()
                contracts = sum(p.size for p in positions)
                new = self.funding.poll_settlement(
                    self.gate, contracts, quote.mt5_mid, self.gate_spec.quanto_multiplier
                )
                for ts, rate in new:
                    self.stats.funding_settlements += 1
                    self.storage.add_funding(ts, rate, 0.0, contracts, quote.mt5_mid)
                # 负费率告警
                if self.funding.ledger.negative_streak >= self.cfg.funding.negative_streak_alert:
                    if self.notifier:
                        self.notifier.warn(
                            "资金费率连续为负",
                            f"已连续 {self.funding.ledger.negative_streak} 期负费率"
                            f"（最长记录 {self.funding.ledger.max_negative_streak} 期）\n"
                            f"当前持仓在付费，按你的设定不做动作，仅提醒。",
                            dedup_key="funding_negative",
                        )
            except Exception as e:
                log.warning("资金费率轮询失败: %s", e)

        # 净值快照
        if now - self._last_equity >= 60:
            self._last_equity = now
            try:
                acct = self.gate.get_account()
                self.storage.add_equity(
                    now_ts(), acct.equity, acct.unrealised_pnl,
                    self.storage.total_funding(), quote.s_signal,
                )
            except Exception:
                pass

    # ================ 仓位视图 ================

    def _position_view(self, quote: Quote) -> PositionView:
        local = self.storage.get_position()
        gate_oz = float(local.get("gate_oz", 0.0))
        mt5_oz = float(local.get("mt5_oz", 0.0))
        unrealized = 0.0
        if not self.cfg.is_live:
            # paper：虚拟持仓的浮盈 = (建仓价差 − 当前价差) × 对冲盎司（基差收窄即盈利）
            oz = min(gate_oz, mt5_oz)
            if oz > 0:
                entry_s = float(local.get("avg_entry_s_signal", 0.0))
                unrealized = (entry_s - quote.s_signal) * oz
        else:
            try:
                for p in self.gate.get_positions():
                    if p.size < 0:
                        # 空头：价格下跌则盈利
                        unrealized += (quote.gate_mark - p.entry_price) * abs(p.size) * self.gate_spec.quanto_multiplier
            except Exception:
                pass
            try:
                for p in self.mt5.positions():
                    if p.volume > 0:
                        unrealized += p.profit
            except Exception:
                pass
        return PositionView(
            gate_oz=gate_oz,
            mt5_oz=mt5_oz,
            avg_entry_s_signal=float(local.get("avg_entry_s_signal", 0.0)),
            unrealized_pnl=unrealized,
            funding_accrued=self.storage.total_funding(),
            fee_paid=self.storage.total_costs(),
        )

    # ================ 开仓 ================

    def _try_open(self, quote: Quote, sig: Signal, is_add: bool = False) -> None:
        if self.executor is None or self.gate_spec is None or self.mt5_spec is None:
            return

        # 费率节点守卫：建仓也避开节点
        if self.funding.is_blocked():
            log.info("费率节点附近（%s），暂缓建仓", self.funding.describe())
            return

        # 风控
        gate_acct = None
        try:
            gate_acct = self.gate.get_account()
        except Exception:
            pass
        mt5_acct = self.mt5.account()
        gate_pos = None
        try:
            for p in self.gate.get_positions():
                if p.size < 0:
                    gate_pos = p
        except Exception:
            pass

        # paper 模式资金 mock：真实账户无资金时也能走通仓位计算链路
        if not self.cfg.is_live:
            pc = self.cfg.paper
            if pc.mock_gate_equity_usdt > 0:
                gate_acct = GateAccount(
                    total=pc.mock_gate_equity_usdt, unrealised_pnl=0.0,
                    position_margin=0.0, order_margin=0.0,
                    available=pc.mock_gate_equity_usdt, currency="USDT",
                    in_dual_mode=False, enable_credit=False,
                    position_initial_margin=0.0, maintenance_rate=0.005,
                    raw=None,
                )
            if pc.mock_mt5_free_margin_usd > 0:
                mt5_acct = Mt5Account(
                    login=0, server="paper-mock", currency="USD",
                    balance=pc.mock_mt5_free_margin_usd,
                    equity=pc.mock_mt5_free_margin_usd, margin=0.0,
                    margin_free=pc.mock_mt5_free_margin_usd, leverage=500,
                )

        local = self.storage.get_position()
        cur_gate_oz = float(local.get("gate_oz", 0.0))
        cur_mt5_oz = float(local.get("mt5_oz", 0.0))

        decision = self.risk.can_open(
            gate_acct, gate_pos, mt5_acct, self.mt5_spec, quote.mt5_mid,
            cur_gate_oz, cur_mt5_oz,
        )
        if not decision.allowed:
            log.info("风控拒绝开仓：%s", decision.reason)
            if decision.severity in ("warn", "critical") and self.notifier:
                self.notifier.warn("风控拒绝开仓", decision.reason)
            return

        # 目标规模
        if gate_acct is None or mt5_acct is None:
            log.warning("拿不到账户信息，跳过开仓")
            return
        sizing = compute_target_oz(
            gate_acct.equity, mt5_acct.margin_free, quote.mt5_mid,
            self.gate_spec, self.mt5_spec, self.cfg.sizing,
            mt5_leverage=mt5_acct.leverage,
        )
        if not sizing.ok:
            log.info("仓位计算结果不可用：%s", sizing.reason)
            return

        total_oz = sizing.actual_oz
        if is_add:
            # 加仓：只加一部分，且不超过剩余额度
            add_oz = min(total_oz / max(self.cfg.sizing.max_tranches, 1), total_oz)
            chunks = split_tranches(add_oz, self.mt5_spec, self.gate_spec, 1, self.cfg.sizing.min_oz)
        else:
            chunks = split_tranches(
                total_oz, self.mt5_spec, self.gate_spec,
                self.cfg.sizing.max_tranches, self.cfg.sizing.min_oz,
            )

        if not chunks:
            log.info("拆份结果为空")
            return

        # 硬上限复核
        notional = sum(chunks) * quote.mt5_mid
        nd = self.risk.check_notional(notional, quote.mt5_mid)
        if not nd.allowed:
            log.info("拒绝开仓：%s", nd.reason)
            return

        log.info(
            "准备建仓：总 %.2f OZ（%.2f USD）拆 %d 份，Gate 权益 %.2f，MT5 free margin %.2f",
            sum(chunks), notional, len(chunks),
            gate_acct.equity, mt5_acct.margin_free,
        )
        if self.notifier:
            self.notifier.info(
                "准备建仓",
                f"触发：z={sig.z:+.2f} dev={sig.dev:+.3f} S_signal={sig.s_signal:+.3f}\n"
                f"规模：{sum(chunks):.2f} OZ / {notional:.2f} USD，拆 {len(chunks)} 份\n"
                f"单份：{[f'{c:.2f}' for c in chunks]}",
            )

        if not self._run_id:
            self._run_id = f"run-{now_ts()}"
        self.strategy.on_enter_planned(chunks[0])

        opened_oz = 0.0
        gate_price_sum = 0.0
        mt5_price_sum = 0.0
        s_signal_sum = 0.0

        for i, chunk in enumerate(chunks):
            if i > 0:
                # 份间间隔
                if self._stop.wait(self.cfg.execution.tranche_interval_s):
                    break
                # 重新取报价
                snap_tick = self.mt5.tick()
                if snap_tick is None:
                    break
                try:
                    spec = self.gate.get_contract()
                    ob = self.gate.get_order_book(limit=5)
                    quote = build_quote(snap_tick, spec, int(time.time()), ob)
                except Exception:
                    break

            res = self.executor.open_tranche(quote, chunk, i + 1, self._run_id)
            if not res.ok:
                self.stats.rollbacks += 1
                log.error("第 %d 份建仓失败：%s", i + 1, res.error)
                if self.notifier:
                    self.notifier.critical("建仓失败", f"第 {i+1} 份失败：{res.error}")
                break

            opened_oz += res.oz
            if res.gate_leg:
                gate_price_sum += res.gate_leg.price * res.oz
            if res.mt5_leg:
                mt5_price_sum += res.mt5_leg.price * res.oz
            s_signal_sum += quote.s_signal * res.oz
            self.stats.tranches_opened += 1
            self.risk.note_entry()

        if opened_oz <= 0:
            # 一份都没开成：策略状态从 ARMED 回滚到 FLAT，否则永远卡死无法再入场
            self.strategy.on_leg_failed("建仓失败：无腿成交")
            log.info("建仓失败，策略状态回滚为 FLAT，等待下次信号")
            return

        if opened_oz > 0:
            local = self.storage.get_position()
            prev_gate = float(local.get("gate_oz", 0.0))
            prev_mt5 = float(local.get("mt5_oz", 0.0))
            prev_s = float(local.get("avg_entry_s_signal", 0.0))
            new_gate = prev_gate + opened_oz
            self.storage.update_position(
                gate_oz=new_gate,
                mt5_oz=prev_mt5 + opened_oz,
                avg_entry_s_signal=(
                    (prev_s * prev_gate + s_signal_sum) / new_gate if new_gate > 0 else 0.0
                ),
                avg_gate_price=gate_price_sum / opened_oz if opened_oz else 0.0,
                avg_mt5_price=mt5_price_sum / opened_oz if opened_oz else 0.0,
                opened_at=local.get("opened_at") or now_ts(),
                updated_at=now_ts(),
            )
            self.strategy.on_position_opened()
            self.stats.entries += 1
            self._used_tranches += len(chunks)
            log.info("建仓完成：新增 %.2f OZ，累计 Gate %.2f / MT5 %.2f",
                     opened_oz, prev_gate + opened_oz, prev_mt5 + opened_oz)
            if self.notifier:
                self.notifier.info(
                    "建仓完成",
                    f"新增 {opened_oz:.2f} OZ\n"
                    f"累计 Gate 空头 {prev_gate + opened_oz:.2f} OZ / MT5 多头 {prev_mt5 + opened_oz:.2f} OZ\n"
                    f"成本估算：taker 手续费 0.075%×16% 返佣后 ≈ 0.012%，maker 0%",
                )

    # ================ 平仓 ================

    def _try_close(self, quote: Quote, reason: str) -> None:
        if self.executor is None:
            return
        local = self.storage.get_position()
        gate_oz = float(local.get("gate_oz", 0.0))
        mt5_oz = float(local.get("mt5_oz", 0.0))
        if gate_oz <= 0 and mt5_oz <= 0:
            self.strategy.on_exit_finished()
            return

        contracts = int(gate_oz / self.gate_spec.quanto_multiplier) if self.gate_spec else 0
        lots = mt5_oz / self.mt5_spec.trade_contract_size if self.mt5_spec else 0.0

        log.info("准备平仓：%s | Gate %d张 / MT5 %.4f手", reason, contracts, lots)
        if self.notifier:
            self.notifier.info("准备平仓", f"{reason}\nGate {contracts} 张 / MT5 {lots:.4f} 手")

        self.strategy.on_exit_started()
        ok, msg = self.executor.close_all(quote, contracts, lots, force=False)
        if ok:
            self.storage.reset_position()
            self.strategy.on_exit_finished()
            self._used_tranches = 0
            self.stats.exits += 1
            log.info("平仓完成")
            if self.notifier:
                self.notifier.info("平仓完成", f"{reason}\n{message_summary(self.storage)}")
        else:
            log.error("平仓未完全成功：%s", msg)
            if self.notifier:
                self.notifier.critical("平仓未完全成功", msg + "\n请立即人工检查两边持仓！")
            # 不重置状态，保持 EXITING，等待下轮重试

    # ================ 紧急减仓 ================

    def emergency_reduce(self, quote: Quote, reason: str) -> None:
        """风控触发的强制减仓，不受费率节点限制。"""
        if self.executor is None:
            return
        local = self.storage.get_position()
        gate_oz = float(local.get("gate_oz", 0.0))
        mt5_oz = float(local.get("mt5_oz", 0.0))
        contracts = int(gate_oz / self.gate_spec.quanto_multiplier) if self.gate_spec else 0
        lots = mt5_oz / self.mt5_spec.trade_contract_size if self.mt5_spec else 0.0
        log.warning("紧急减仓：%s", reason)
        ok, msg = self.executor.close_all(quote, contracts, lots, force=True)
        if ok:
            self.storage.reset_position()
            self.strategy.on_exit_finished()
            self._used_tranches = 0
        if self.notifier:
            self.notifier.critical("紧急减仓", f"{reason}\n结果：{msg}")


def message_summary(storage: Storage) -> str:
    pos = storage.get_position()
    return (
        f"累计资金费 {storage.total_funding():+.2f} USD\n"
        f"累计成本 {storage.total_costs():.2f} USD"
    )
