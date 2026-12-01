"""双 MT5 方案的主引擎：采集线程 + 主循环 + 状态机驱动。

与 engine.py（Gate × MT5）的差异：
- 两个采集线程（空腿 GC / 多腿 XAUUSD），各自是一个 worker 子进程
- 没有资金费率轮询、没有费率节点守卫
- 主循环做**两腿报价对齐**（两个 broker 的服务器时间各自独立估算 UTC 偏移）

并发模型：
- worker 子进程内部各自持有 MT5 IPC，主进程通过管道发命令
- 两个采集线程只写快照，绝不触发交易
- 主循环是唯一决策者，下单走 DualExecutor 的全局锁
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .adapters.remote_mt5 import RemoteMt5Client
from .clock import now_ts
from .dual_executor import DualExecutor
from .dual_pricing import (
    DualQuote,
    DualQuoteAligner,
    build_dual_quote,
    compute_dual_target_oz,
    split_dual_tranches,
)
from .dual_recon import DualReconciler
from .dual_risk import DualRiskManager
from .dual_strategy import (
    DualPositionView,
    DualStrategy,
    DualStrategyConfigView,
    Signal,
    State,
)
from .indicators import BarAggregator, RollingStats
from .storage import Storage

log = logging.getLogger(__name__)


@dataclass
class DualSnapshot:
    """采集线程写的共享快照。"""
    short_tick: Any = None
    short_utc_ts: int | None = None
    short_ts_wall: float = 0.0
    long_tick: Any = None
    long_utc_ts: int | None = None
    long_ts_wall: float = 0.0
    error: str = ""


@dataclass
class DualEngineStats:
    loops: int = 0
    entries: int = 0
    exits: int = 0
    tranches_opened: int = 0
    rollbacks: int = 0
    recon_drift: int = 0
    last_error: str = ""
    started_at: int = field(default_factory=now_ts)


class DualHedgeEngine:
    def __init__(
        self,
        cfg,
        short_client: RemoteMt5Client,
        long_client: RemoteMt5Client,
        storage: Storage,
        notifier=None,
    ):
        self.cfg = cfg
        self.short = short_client
        self.long = long_client
        self.storage = storage
        self.notifier = notifier

        self.snapshot = DualSnapshot()
        self._snap_lock = threading.Lock()

        self.short_spec = None
        self.long_spec = None

        self.stats = DualEngineStats()
        self._stop = threading.Event()

        # 指标
        self.rolling = RollingStats(cfg.signal.window_bars)
        self.bars = BarAggregator(cfg.signal.bar_seconds)
        self._bars_ingested = 0

        self.aligner = DualQuoteAligner(
            tolerance_s=cfg.legs.quote_align_tolerance_s,
            stale_s=cfg.risk.stale_tick_s,
        )
        self.risk = DualRiskManager(cfg, cfg.root)
        self.strategy = DualStrategy(
            DualStrategyConfigView(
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
        self.executor: DualExecutor | None = None
        self.reconciler: DualReconciler | None = None

        self._threads: list[threading.Thread] = []
        self._last_recon = 0.0
        self._last_equity = 0.0
        self._used_tranches = 0
        self._run_id = ""

    # ================ 启动 ================

    def _seed_rolling(self) -> None:
        """用历史基差 bar 预热滚动窗口。

        双 MT5 方案**默认不预热**：现有历史数据 data/basis_15m_clean.json 来自
        Gate × MT5 方案，基差口径是 (Gate_mark − MT5_mid)，
        与双 MT5 的 (GC_mid − XAUUSD_mid) 口径不同，
        混用会让 z-score 基准完全错乱。

        若之后采集到双 MT5 口径的历史基差，把文件放到
        data/dual_basis_15m.json 并改 config 里的 signal.seed_path 即可启用。
        """
        seed_path = self.cfg.signal.seed_path
        warmup_hours = self.cfg.signal.window_bars * self.cfg.signal.bar_seconds // 3600
        if not seed_path:
            log.info(
                "未配置信号历史数据，指标窗口从零开始（约需 %d 小时预热）", warmup_hours
            )
            return
        p = self.cfg.abspath(seed_path)
        if not p.exists():
            log.warning("信号预热文件不存在: %s，窗口从零开始", p)
            return
        if "basis_15m_clean" in seed_path:
            log.warning(
                "⚠ seed_path=%s 是 Gate 口径的历史基差，与双 MT5 口径不一致，"
                "已跳过预热。如需预热请提供双 MT5 口径的历史数据文件。", seed_path,
            )
            return
        try:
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
            "指标预热：加载 %d 根历史 bar，窗口 %d/%d",
            len(taken), len(self.rolling), self.cfg.signal.window_bars,
        )

    def start(self) -> bool:
        log.info("=== 启动双 MT5 对冲引擎（mode=%s）===", self.cfg.mode)

        # 连接空腿（GC）
        if not self.short.connect():
            log.error("空腿 MT5 连接失败，退出")
            return False
        self.short_spec = self.short.load_spec()
        if self.short_spec is None:
            log.error("无法读取空腿合约规格，退出")
            return False

        # 连接多腿（XAUUSD）
        if not self.long.connect():
            log.error("多腿 MT5 连接失败，退出")
            return False
        self.long_spec = self.long.load_spec()
        if self.long_spec is None:
            log.error("无法读取多腿合约规格，退出")
            return False

        if not self.setup():
            return False

        # 启动采集线程
        self._spawn(self._short_loop, "short-poll")
        self._spawn(self._long_loop, "long-poll")

        log.info("引擎已启动，主循环间隔 %.1fs", self.cfg.runtime.loop_interval_s)
        return True

    def setup(self) -> bool:
        """连接之后的初始化：规格校验、预热、执行器、对账、状态恢复。

        与 start() 分开是为了可测试（测试可以注入假的 client，不碰真实终端）。
        """
        if self.short_spec is None or self.long_spec is None:
            log.error("setup() 必须在 load_spec() 之后调用")
            return False

        for client, spec, label in (
            (self.short, self.short_spec, "空腿/GC"),
            (self.long, self.long_spec, "多腿/XAUUSD"),
        ):
            ok, detail = client.check_swap_expectation()
            if not ok:
                log.warning("[%s] 免息校验不通过：%s", label, detail)
                if self.notifier:
                    self.notifier.warn(f"{label} 免息校验不通过", detail)
            else:
                log.info("[%s] 免息校验：%s", label, detail)

        self._seed_rolling()

        self.executor = DualExecutor(
            self.cfg, self.short, self.long, self.storage,
            self.short_spec, self.long_spec, self.notifier,
        )
        self.reconciler = DualReconciler(
            self.cfg, self.short, self.long, self.storage,
            self.short_spec, self.long_spec, self.notifier,
        )

        # 恢复未确认订单
        pending = self.executor.recover_pending()
        if pending:
            log.warning("恢复 %d 条未确认 tranche", len(pending))

        # 初始对账
        res = self.reconciler.run()
        log.info("初始对账：%s", "一致" if res.ok else res.message)

        # 恢复策略状态
        local = self.storage.get_dual_position()
        short_oz = float(local.get("short_oz", 0.0))
        long_oz = float(local.get("long_oz", 0.0))
        if short_oz > 0 and long_oz > 0:
            self.strategy.on_position_opened()
            log.info(
                "检测到已有持仓 GC %.2fOZ / XAUUSD %.2fOZ，策略状态恢复为 HOLDING",
                short_oz, long_oz,
            )

        if self.notifier:
            self.notifier.info(
                "双 MT5 对冲系统启动",
                f"模式：{self.cfg.mode}\n"
                f"空腿：{self.short_spec.symbol} @ {self.cfg.legs.short_leg.terminal_path}\n"
                f"多腿：{self.long_spec.symbol} @ {self.cfg.legs.long_leg.terminal_path}\n"
                f"参数：k_z={self.cfg.signal.k_z} 窗口={self.cfg.signal.window_bars}bar\n"
                f"仓位上限：{self.cfg.sizing.hard_cap_notional_usd} USD\n"
                f"方向：只做空 GC + 买 XAUUSD",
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
        self.short.disconnect()
        self.long.disconnect()

    # ================ 采集线程 ================

    def _short_loop(self) -> None:
        while not self._stop.is_set():
            try:
                tick, utc_ts = self._poll_tick(self.short)
                if tick is not None:
                    with self._snap_lock:
                        self.snapshot.short_tick = tick
                        self.snapshot.short_utc_ts = utc_ts
                        self.snapshot.short_ts_wall = time.time()
            except Exception as e:
                log.warning("空腿采集异常: %s", e)
                with self._snap_lock:
                    self.snapshot.error = f"short: {e}"
            self._stop.wait(self.cfg.runtime.mt5_poll_s)

    def _long_loop(self) -> None:
        while not self._stop.is_set():
            try:
                tick, utc_ts = self._poll_tick(self.long)
                if tick is not None:
                    with self._snap_lock:
                        self.snapshot.long_tick = tick
                        self.snapshot.long_utc_ts = utc_ts
                        self.snapshot.long_ts_wall = time.time()
            except Exception as e:
                log.warning("多腿采集异常: %s", e)
                with self._snap_lock:
                    self.snapshot.error = f"long: {e}"
            self._stop.wait(self.cfg.runtime.mt5_poll_s)

    def _poll_tick(self, client: RemoteMt5Client):
        """取 tick 并换算为 UTC 时间戳。

        每个终端的 broker 服务器时间偏移是独立的，RemoteMt5Client 各自维护
        自己的 ServerClock。
        """
        return client.tick_utc()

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
            snap = DualSnapshot(
                short_tick=self.snapshot.short_tick,
                short_utc_ts=self.snapshot.short_utc_ts,
                short_ts_wall=self.snapshot.short_ts_wall,
                long_tick=self.snapshot.long_tick,
                long_utc_ts=self.snapshot.long_utc_ts,
                long_ts_wall=self.snapshot.long_ts_wall,
                error=self.snapshot.error,
            )

        if snap.short_tick is None or snap.long_tick is None:
            return
        if snap.short_utc_ts is None or snap.long_utc_ts is None:
            return

        # 两腿报价对齐
        quality = self.aligner.check(snap.short_utc_ts, snap.long_utc_ts, now_ts())
        if not quality.ok:
            log.debug("报价不可用: %s", quality.reason)
            return

        quote = build_dual_quote(
            snap.short_tick, snap.long_tick, snap.short_utc_ts, snap.long_utc_ts
        )

        # 更新指标
        self.bars.add("s_signal", now_ts(), quote.s_signal)
        self.bars.tick()
        while self._bars_ingested < len(self.bars.completed):
            ts, val = self.bars.completed[self._bars_ingested]
            self.rolling.add(val)
            self._bars_ingested += 1
        state = self.rolling.state(quote.s_signal)

        sig = Signal(
            z=state.z, dev=state.dev, s_signal=quote.s_signal, s_exec=quote.s_exec,
            ma=state.ma, std=state.std, ready=state.ready,
        )

        # 落盘价差样本
        if self.stats.loops % 10 == 0:
            self.storage.add_spread(
                now_ts(), quote.s_signal, quote.s_exec, quote.long_mid,
                quote.short_mid, sig.z, sig.ma, sig.std,
            )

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

    def _periodic(self, quote: DualQuote) -> None:
        now = time.time()

        # 对账
        if self.reconciler and now - self._last_recon >= self.cfg.runtime.recon_interval_s:
            self._last_recon = now
            res = self.reconciler.run()
            if not res.ok and res.has_drift:
                self.stats.recon_drift += 1

        # 净值快照（两个腿的账户权益）
        if now - self._last_equity >= 60:
            self._last_equity = now
            try:
                s_acct = self.short.account()
                l_acct = self.long.account()
                if s_acct and l_acct:
                    self.storage.add_equity(
                        now_ts(), l_acct.equity, l_acct.equity - l_acct.balance,
                        0.0, quote.s_signal,
                    )
            except Exception as e:
                log.debug("净值快照失败: %s", e)

    # ================ 仓位视图 ================

    def _position_view(self, quote: DualQuote) -> DualPositionView:
        local = self.storage.get_dual_position()
        short_oz = float(local.get("short_oz", 0.0))
        long_oz = float(local.get("long_oz", 0.0))

        unrealized = 0.0
        if not self.cfg.is_live:
            # paper：价差收窄即盈利
            oz = min(short_oz, long_oz)
            if oz > 0:
                entry_s = float(local.get("avg_entry_s_signal", 0.0))
                unrealized = (entry_s - quote.s_signal) * oz
        else:
            try:
                for p in self.short.positions(self.short_spec.symbol):
                    if p.is_short:
                        unrealized += p.profit
            except Exception:
                pass
            try:
                for p in self.long.positions(self.long_spec.symbol):
                    if p.is_long:
                        unrealized += p.profit
            except Exception:
                pass

        return DualPositionView(
            short_oz=short_oz,
            long_oz=long_oz,
            avg_entry_s_signal=float(local.get("avg_entry_s_signal", 0.0)),
            unrealized_pnl=unrealized,
            cost_paid=float(local.get("dual_cost", 0.0)),
        )

    # ================ 开仓 ================

    def _try_open(self, quote: DualQuote, sig: Signal, is_add: bool = False) -> None:
        if self.executor is None or self.short_spec is None or self.long_spec is None:
            return

        short_acct = self.short.account()
        long_acct = self.long.account()

        local = self.storage.get_dual_position()
        cur_short_oz = float(local.get("short_oz", 0.0))
        cur_long_oz = float(local.get("long_oz", 0.0))

        decision = self.risk.can_open(
            short_acct, long_acct, quote.long_mid, cur_short_oz, cur_long_oz,
        )
        if not decision.allowed:
            log.info("风控拒绝开仓：%s", decision.reason)
            if decision.severity in ("warn", "critical") and self.notifier:
                self.notifier.warn("风控拒绝开仓", decision.reason)
            return

        if short_acct is None or long_acct is None:
            log.warning("拿不到账户信息，跳过开仓")
            return

        sizing = compute_dual_target_oz(
            short_acct.margin_free, long_acct.margin_free, quote.long_mid,
            self.short_spec, self.long_spec, self.cfg.sizing,
            short_leverage=short_acct.leverage, long_leverage=long_acct.leverage,
        )
        if not sizing.ok:
            log.info("仓位计算结果不可用：%s", sizing.reason)
            return

        total_oz = sizing.actual_oz
        if is_add:
            add_oz = min(total_oz / max(self.cfg.sizing.max_tranches, 1), total_oz)
            chunks = split_dual_tranches(
                add_oz, self.short_spec, self.long_spec, 1, self.cfg.sizing.min_oz
            )
        else:
            chunks = split_dual_tranches(
                total_oz, self.short_spec, self.long_spec,
                self.cfg.sizing.max_tranches, self.cfg.sizing.min_oz,
            )

        if not chunks:
            log.info("拆份结果为空")
            return

        # 硬上限复核
        notional = sum(chunks) * quote.long_mid
        nd = self.risk.check_notional(notional, quote.long_mid)
        if not nd.allowed:
            log.info("拒绝开仓：%s", nd.reason)
            return

        log.info(
            "准备建仓：z=%+.2f dev=%+.3f S=%+.3f 总 %.2f OZ（%.2f USD）拆 %d 份，空腿 free %.2f，多腿 free %.2f",
            sig.z, sig.dev, sig.s_signal, sum(chunks), notional, len(chunks),
            short_acct.margin_free, long_acct.margin_free,
        )
        if self.notifier:
            self.notifier.info(
                "准备建仓",
                f"触发：z={sig.z:+.2f} dev={sig.dev:+.3f} S_signal={sig.s_signal:+.3f}\n"
                f"规模：{sum(chunks):.2f} OZ / {notional:.2f} USD，拆 {len(chunks)} 份\n"
                f"单份：{[f'{c:.2f}' for c in chunks]}\n"
                f"方向：空 {self.short_spec.symbol} + 多 {self.long_spec.symbol}",
            )

        if not self._run_id:
            self._run_id = f"dual-run-{now_ts()}"
        self.strategy.on_enter_planned(chunks[0])

        opened_oz = 0.0
        short_price_sum = 0.0
        long_price_sum = 0.0
        s_signal_sum = 0.0

        for i, chunk in enumerate(chunks):
            if i > 0:
                if self._stop.wait(self.cfg.execution.tranche_interval_s):
                    break
                # 重新取报价
                s_tick, s_utc = self.short.tick_utc()
                l_tick, l_utc = self.long.tick_utc()
                if s_tick is None or l_tick is None or s_utc is None or l_utc is None:
                    break
                quote = build_dual_quote(s_tick, l_tick, s_utc, l_utc)

            res = self.executor.open_tranche(quote, chunk, i + 1, self._run_id)
            if not res.ok:
                self.stats.rollbacks += 1
                log.error("第 %d 份建仓失败：%s", i + 1, res.error)
                if self.notifier:
                    self.notifier.critical("建仓失败", f"第 {i+1} 份失败：{res.error}")
                break

            opened_oz += res.oz
            if res.short_leg:
                short_price_sum += res.short_leg.price * res.oz
            if res.long_leg:
                long_price_sum += res.long_leg.price * res.oz
            s_signal_sum += quote.s_signal * res.oz
            self.stats.tranches_opened += 1
            self.risk.note_entry()

        if opened_oz <= 0:
            self.strategy.on_leg_failed("建仓失败：无腿成交")
            log.info("建仓失败，策略状态回滚为 FLAT，等待下次信号")
            return

        if opened_oz > 0:
            local = self.storage.get_dual_position()
            prev_short = float(local.get("short_oz", 0.0))
            prev_long = float(local.get("long_oz", 0.0))
            prev_s = float(local.get("avg_entry_s_signal", 0.0))
            new_short = prev_short + opened_oz
            new_long = prev_long + opened_oz
            self.storage.update_dual_position(
                short_oz=new_short,
                long_oz=new_long,
                avg_entry_s_signal=(
                    (prev_s * prev_short + s_signal_sum) / new_short if new_short > 0 else 0.0
                ),
                avg_short_price=(
                    short_price_sum / opened_oz if opened_oz else 0.0
                ),
                avg_long_price=(
                    long_price_sum / opened_oz if opened_oz else 0.0
                ),
                opened_at=local.get("opened_at") or now_ts(),
                updated_at=now_ts(),
            )
            self.strategy.on_position_opened()
            self.stats.entries += 1
            self._used_tranches += len(chunks)
            log.info(
                "建仓完成：新增 %.2f OZ，累计 GC %.2f / XAUUSD %.2f",
                opened_oz, new_short, new_long,
            )
            if self.notifier:
                self.notifier.info(
                    "建仓完成",
                    f"新增 {opened_oz:.2f} OZ\n"
                    f"累计 GC 空头 {new_short:.2f} OZ / XAUUSD 多头 {new_long:.2f} OZ",
                )

    # ================ 平仓 ================

    def _try_close(self, quote: DualQuote, reason: str) -> None:
        if self.executor is None or self.short_spec is None or self.long_spec is None:
            return
        local = self.storage.get_dual_position()
        short_oz = float(local.get("short_oz", 0.0))
        long_oz = float(local.get("long_oz", 0.0))
        if short_oz <= 0 and long_oz <= 0:
            self.strategy.on_exit_finished()
            return

        short_lots = short_oz / self.short_spec.trade_contract_size
        long_lots = long_oz / self.long_spec.trade_contract_size

        log.info(
            "准备平仓：%s | GC %.4f手 / XAUUSD %.4f手",
            reason, short_lots, long_lots,
        )
        if self.notifier:
            self.notifier.info(
                "准备平仓",
                f"{reason}\nGC {short_lots:.4f} 手 / XAUUSD {long_lots:.4f} 手",
            )

        self.strategy.on_exit_started()
        ok, msg = self.executor.close_all(quote, short_lots, long_lots)
        if ok:
            self.storage.reset_dual_position()
            self.strategy.on_exit_finished()
            self._used_tranches = 0
            self.stats.exits += 1
            log.info("平仓完成")
            if self.notifier:
                self.notifier.info("平仓完成", reason)
        else:
            log.error("平仓未完全成功：%s", msg)
            if self.notifier:
                self.notifier.critical("平仓未完全成功", msg + "\n请立即人工检查两个终端的持仓！")
            # 不重置状态，保持 EXITING，等待下轮重试
