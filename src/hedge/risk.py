"""风控：保证金水位、仓位上限、裸露限制、kill switch。

用户明确要求：不设价格止损。
因此风控全部来自「仓位与保证金」维度 + 人工介入告警。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from .adapters.gate_adapter import GateAccount, GatePosition
from .adapters.mt5_adapter import Mt5Account, Mt5Spec

log = logging.getLogger(__name__)


@dataclass
class RiskDecision:
    allowed: bool
    reason: str = ""
    severity: str = "info"   # info | warn | critical


class RiskManager:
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
        gate_acct: GateAccount | None,
        gate_pos: GatePosition | None,
        mt5_acct: Mt5Account | None,
        mt5_spec: Mt5Spec | None,
        price: float,
    ) -> RiskDecision:
        """检查保证金水位。触及告急线 -> 允许减仓。"""
        if gate_acct and gate_pos and gate_pos.size:
            equity = gate_acct.equity
            margin = gate_acct.position_margin
            if equity > 0 and margin > 0:
                ratio = margin / equity
                maint = gate_acct.maintenance_rate or 0.005
                threshold = maint * self.cfg.risk.maintenance_margin_mult
                if ratio > threshold:
                    return RiskDecision(
                        False,
                        f"Gate 保证金水位告急：占用/权益={ratio:.2%} > 阈值 {threshold:.2%}"
                        f"（维持保证金率 {maint:.2%} × {self.cfg.risk.maintenance_margin_mult}）",
                        "critical",
                    )
        if mt5_acct and mt5_spec:
            if mt5_acct.margin_free <= 0 and mt5_acct.margin > 0:
                return RiskDecision(False, "MT5 free margin 已耗尽", "critical")
        return RiskDecision(True)

    # ---------------- 裸露检查 ----------------

    def check_leg_exposure(self, gate_oz: float, mt5_oz: float, total_oz: float) -> RiskDecision:
        """单腿裸露检查。超过上限则拒绝继续建仓。"""
        if total_oz <= 0:
            return RiskDecision(True)
        ratio = abs(gate_oz - mt5_oz) / total_oz
        limit = self.cfg.execution.max_leg_exposure_ratio
        if ratio > limit:
            return RiskDecision(
                False,
                f"单腿裸露 {ratio:.1%} 超过上限 {limit:.1%}"
                f"（Gate {gate_oz:.2f}OZ / MT5 {mt5_oz:.2f}OZ）",
                "warn",
            )
        return RiskDecision(True)

    # ---------------- 总名义上限 ----------------

    def check_notional(self, notional: float, price: float) -> RiskDecision:
        cap = self.cfg.sizing.hard_cap_notional_usd
        if cap > 0 and notional > cap:
            return RiskDecision(False, f"总名义 {notional:.2f} USD 超过硬上限 {cap:.2f}", "warn")
        return RiskDecision(True)

    # ---------------- 综合开仓检查 ----------------

    def can_open(
        self,
        gate_acct: GateAccount | None,
        gate_pos: GatePosition | None,
        mt5_acct: Mt5Account | None,
        mt5_spec: Mt5Spec | None,
        price: float,
        gate_oz: float,
        mt5_oz: float,
    ) -> RiskDecision:
        d = self.can_enter()
        if not d.allowed:
            return d
        d = self.check_margin(gate_acct, gate_pos, mt5_acct, mt5_spec, price)
        if not d.allowed:
            return d
        d = self.check_leg_exposure(gate_oz, mt5_oz, max(gate_oz, mt5_oz))
        if not d.allowed:
            return d
        return RiskDecision(True)

    # ---------------- 减仓判断 ----------------

    def should_reduce(
        self,
        gate_acct: GateAccount | None,
        gate_pos: GatePosition | None,
        mt5_acct: Mt5Account | None,
        mt5_spec: Mt5Spec | None,
        price: float,
    ) -> tuple[bool, str]:
        """是否需要强制减仓（不守费率节点限制）。"""
        d = self.check_margin(gate_acct, gate_pos, mt5_acct, mt5_spec, price)
        if not d.allowed:
            return True, d.reason
        return False, ""