"""双 MT5 方案的策略状态机（纯逻辑，可单测）。

与 strategy.py 的差异：
- 没有资金费率，因此没有「费率节点守卫」，也没有 funding 项
- 方向固定：只做空 short_leg（GC）+ 做多 long_leg（XAUUSD）
  即 S_signal 偏高时入场，等价于原方案的「只做空永续 + 做多现货」
- 出场完全靠价差收敛（z-score 回归 + 净浮盈为正）

状态流转：
    FLAT --(偏离触发)--> ARMED --(建仓完成)--> HOLDING
    HOLDING --(价差收敛 & 盈利)--> EXITING --> FLAT
    HOLDING --(价差走阔，可加仓)--> 保持 HOLDING（追加 tranche）

用户要求：
- 只做空 GC + 买 XAUUSD（单向）
- 价差不回归则一直持有
- 不设止损
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field


class State(enum.Enum):
    FLAT = "FLAT"
    ARMED = "ARMED"
    HOLDING = "HOLDING"
    EXITING = "EXITING"


@dataclass
class Signal:
    """入场信号。"""
    z: float
    dev: float
    s_signal: float
    s_exec: float
    ma: float
    std: float
    ready: bool

    @property
    def valid(self) -> bool:
        return self.ready


@dataclass
class DualPositionView:
    """当前持仓视图。"""
    short_oz: float = 0.0         # 空头腿盎司数（GC）
    long_oz: float = 0.0          # 多头腿盎司数（XAUUSD）
    avg_entry_s_signal: float = 0.0   # 建仓时平均信号价差
    unrealized_pnl: float = 0.0       # 合计浮动盈亏（USD）
    cost_paid: float = 0.0            # 累计成本（点差等，正=支出）

    @property
    def total_oz(self) -> float:
        return min(self.short_oz, self.long_oz)

    @property
    def net_profit(self) -> float:
        return self.unrealized_pnl - self.cost_paid

    @classmethod
    def for_test(
        cls,
        short_oz: float = 0.0,
        long_oz: float = 0.0,
        avg_entry_s_signal: float = 0.0,
        net_profit: float = 0.0,
    ) -> "DualPositionView":
        return cls(
            short_oz=short_oz,
            long_oz=long_oz,
            avg_entry_s_signal=avg_entry_s_signal,
            unrealized_pnl=net_profit,
            cost_paid=0.0,
        )


@dataclass
class Decision:
    """状态机输出。"""
    state: State
    action: str                  # hold | enter | exit | add | none
    reason: str = ""
    tranches: list[float] = field(default_factory=list)


@dataclass
class DualStrategyConfigView:
    """策略参数（从 AppConfig 抽取，便于单测）。"""
    k_z: float = 2.0
    k_dev: float = 0.0
    s_exec_min: float = 0.0
    take_profit_usd: float = 0.0
    take_profit_z: float = 0.5
    min_net_profit_usd: float = 0.5
    allow_short_only: bool = True
    max_tranches: int = 5


class DualStrategy:
    """双 MT5 对冲策略状态机。无副作用，纯判定。"""

    def __init__(self, cfg: DualStrategyConfigView):
        self.cfg = cfg
        self.state = State.FLAT
        self._entry_tranches: list[float] = []
        self._pending_tranches: list[float] = []

    # ---------------- 事件 ----------------

    def on_enter_planned(self, tranche_oz: float) -> None:
        """准备建仓。"""
        self.state = State.ARMED

    def on_leg_failed(self, reason: str) -> Decision:
        """对冲腿失败 -> 回滚，停止后续。"""
        self.state = State.FLAT
        self._entry_tranches.clear()
        self._pending_tranches.clear()
        return Decision(State.FLAT, "none", f"回滚：{reason}")

    def on_position_opened(self) -> None:
        self.state = State.HOLDING

    def on_exit_started(self) -> None:
        self.state = State.EXITING

    def on_exit_finished(self) -> None:
        self.state = State.FLAT
        self._entry_tranches.clear()
        self._pending_tranches.clear()

    # ---------------- 入场判定 ----------------

    def check_entry(self, sig: Signal) -> Decision:
        """是否应该入场。"""
        if self.state != State.FLAT:
            return Decision(self.state, "none", f"当前状态 {self.state.value}，不重复入场")
        if not sig.valid:
            return Decision(self.state, "none", "样本不足，指标未就绪")

        # 单向：只做空 GC + 买 XAUUSD，即价差偏高时入场
        if self.cfg.allow_short_only and sig.z <= 0:
            return Decision(
                self.state, "none",
                f"偏离方向为负 (z={sig.z:+.2f})，本策略只做空 GC+买 XAUUSD，跳过",
            )
        if sig.z < self.cfg.k_z:
            return Decision(self.state, "none", f"z={sig.z:+.2f} 未达阈值 {self.cfg.k_z:.2f}")
        if self.cfg.k_dev > 0 and sig.dev < self.cfg.k_dev:
            return Decision(
                self.state, "none",
                f"绝对偏离 {sig.dev:+.3f} USD/OZ 未达下限 {self.cfg.k_dev:.3f}",
            )
        if sig.s_exec < self.cfg.s_exec_min:
            return Decision(
                self.state, "none",
                f"执行价差 {sig.s_exec:+.3f} 低于地板 {self.cfg.s_exec_min:.3f}",
            )
        return Decision(
            self.state, "enter",
            f"触发入场：z={sig.z:+.2f} >= {self.cfg.k_z:.2f}, "
            f"dev={sig.dev:+.3f} USD/OZ, S_exec={sig.s_exec:+.3f}",
        )

    # ---------------- 出场判定 ----------------

    def check_exit(self, sig: Signal, pos: DualPositionView) -> Decision:
        """是否应该止盈离场。"""
        if self.state != State.HOLDING:
            return Decision(self.state, "none", f"当前状态 {self.state.value}，无需出场")

        if pos.net_profit <= 0:
            return Decision(self.state, "none", f"净浮盈 {pos.net_profit:+.3f} USD <= 0，价差未收敛到盈利区")

        profit_ok = pos.net_profit >= self.cfg.min_net_profit_usd
        if not profit_ok:
            return Decision(
                self.state, "none",
                f"净浮盈 {pos.net_profit:+.3f} USD 未达最小盈利 {self.cfg.min_net_profit_usd:.3f}",
            )

        if self.cfg.take_profit_z > 0 and sig.ready and sig.z <= self.cfg.take_profit_z:
            return Decision(
                self.state, "exit",
                f"止盈：z={sig.z:+.2f} <= {self.cfg.take_profit_z:.2f}，净浮盈 {pos.net_profit:+.3f} USD",
            )
        if self.cfg.take_profit_usd > 0:
            retrace = pos.avg_entry_s_signal - sig.s_exec
            if retrace >= self.cfg.take_profit_usd:
                return Decision(
                    self.state, "exit",
                    f"止盈：价差回撤 {retrace:+.3f} >= {self.cfg.take_profit_usd:.3f} USD/OZ，"
                    f"净浮盈 {pos.net_profit:+.3f} USD",
                )
        return Decision(self.state, "none", "止盈条件未满足，继续持有")

    # ---------------- 加仓判定 ----------------

    def check_add(self, sig: Signal, pos: DualPositionView, used_tranches: int) -> Decision:
        """价差走阔时可加仓（扩大对冲规模）。"""
        if self.state != State.HOLDING:
            return Decision(self.state, "none", "非持仓状态，不加仓")
        if used_tranches >= self.cfg.max_tranches:
            return Decision(self.state, "none", f"已达最大份数 {self.cfg.max_tranches}")
        if not sig.valid or sig.z <= 0:
            return Decision(self.state, "none", "偏离方向或指标不满足加仓条件")
        if sig.z < self.cfg.k_z:
            return Decision(self.state, "none", f"z={sig.z:+.2f} 未达 {self.cfg.k_z:.2f}，不加仓")
        return Decision(self.state, "add", f"加仓：z={sig.z:+.2f}，偏离走阔")
