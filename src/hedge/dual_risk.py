"""双 MT5 方案的风控：保证金水位、仓位上限、裸露限制、kill switch。

与 risk.py（Gate × MT5）的区别：
- 没有 Gate 权益/爆仓维度的约束，只有两个 MT5 账户各自的保证金
- 但要额外检查**两腿账户是否都是同一个人的账号**，
  以及**两腿持仓量是否对等**（裸露检查）

用户明确要求：不设价格止损。
因此风控全部来自「仓位与保证金」维度 + 人工介入告警。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from .adapters.mt5_adapter import Mt5Account

log = logging.getLogger(__name__)


@dataclass
class RiskDecision:
    allowed: bool
    reason: str = ""
    severity: str = "info"   # info | warn | critical


class DualRiskManager:
    def __init__(self, cfg, root: Path):
        self.cfg = cfg
        self.root = root
        self._entry_dates: list[str] = []

    # ---------------- kill switch ----------------

    @property
    def kill_switch(self) -> bool:
        return (self.root / self.cfg.risk.kill_switch_file).exists()

    # ---------------- 每日开仓计数 ----------------

    @staticmethod
    def _today() -> str:
        from .clock import now_utc

        return now_utc().strftime("%Y-%m-%d")

    def note_entry(self) -> None:
        self._entry_dates.append(self._today())

    @property
    def daily_entries(self) -> int:
        today = self._today()
        self._entry_dates = [d for d in self._entry_dates if d == today]
        return len(self._entry_dates)

    def can_enter(self) -> RiskDecision:
        if self.kill_switch:
            return RiskDecision(False, "kill switch 已启用（STOP 文件存在），只平不开", "critical")
        if self.daily_entries >= self.cfg.risk.max_daily_entries:
            return RiskDecision(
                False,
                f"今日开仓次数已达上限 {self.daily_entries}/{self.cfg.risk.max_daily_entries}",
                "warn",
            )
        return RiskDecision(True)

    # ---------------- 保证金水位 ----------------

    def check_margin(
        self,
        short_acct: Mt5Account | None,
        long_acct: Mt5Account | None,
        price: float,
    ) -> RiskDecision:
        """检查两条腿的保证金水位。

        触���告急线 -> 拒绝开仓（但仍允许平仓）。
        """
        for label, acct in (("空腿(GC)", short_acct), ("多腿(XAUUSD)", long_acct)):
            if acct is None:
                continue
            if acct.margin_free <= 0 and acct.margin > 0:
                return RiskDecision(False, f"{label} free margin 已耗尽", "critical")
            # 权益相对余额的偏离过大（浮亏严重）
            if acct.balance > 0 and acct.equity < acct.balance * 0.5:
                return RiskDecision(
                    False,
                    f"{label} 权益 {acct.equity:.2f} 低于余额 {acct.balance:.2f} 的一半，浮亏严重",
                    "critical",
                )
        return RiskDecision(True)

    # ---------------- 裸露检查 ----------------

    def check_leg_exposure(self, short_oz: float, long_oz: float, total_oz: float) -> RiskDecision:
        """单腿裸露检查。超过上限则拒绝继续建仓。"""
        if total_oz <= 0:
            return RiskDecision(True)
        ratio = abs(short_oz - long_oz) / total_oz
        limit = self.cfg.execution.max_leg_exposure_ratio
        if ratio > limit:
            return RiskDecision(
                False,
                f"单腿裸露 {ratio:.1%} 超过上限 {limit:.1%}"
                f"（GC {short_oz:.2f}OZ / XAUUSD {long_oz:.2f}OZ）",
                "warn",
            )
        return RiskDecision(True)

    # ---------------- 总名义上限 ----------------

    def check_notional(self, notional: float, price: float) -> RiskDecision:
        cap = self.cfg.sizing.hard_cap_notional_usd
        if cap > 0 and notional > cap:
            return RiskDecision(False, f"总名义 {notional:.2f} USD 超过硬上限 {cap:.2f}", "warn")
        return RiskDecision(True)

    # ---------------- 账号一致性 ----------------

    def check_accounts(
        self, short_acct: Mt5Account | None, long_acct: Mt5Account | None
    ) -> RiskDecision:
        """检查两腿账号。

        必须是**两个不同账号**（两个终端各登录一个账号）。
        如果是同一个账号，说明配置有误 —— 同账号下对冲没有意义，
        且容易在净持仓模式下互相抵消。
        """
        if short_acct is None or long_acct is None:
            return RiskDecision(True)
        if short_acct.login == long_acct.login:
            return RiskDecision(
                False,
                f"两腿登录的是同一个账号 {short_acct.login}，"
                f"双终端对冲需要两个不同的 MT5 账号",
                "critical",
            )
        return RiskDecision(True)

    # ---------------- 综合开仓检查 ----------------

    def can_open(
        self,
        short_acct: Mt5Account | None,
        long_acct: Mt5Account | None,
        price: float,
        short_oz: float,
        long_oz: float,
    ) -> RiskDecision:
        d = self.can_enter()
        if not d.allowed:
            return d
        d = self.check_accounts(short_acct, long_acct)
        if not d.allowed:
            return d
        d = self.check_margin(short_acct, long_acct, price)
        if not d.allowed:
            return d
        d = self.check_leg_exposure(short_oz, long_oz, max(short_oz, long_oz))
        if not d.allowed:
            return d
        return RiskDecision(True)
