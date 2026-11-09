"""资金费率：账本、节点守卫封装、符号监控。

要点：
- 费率 > 0 → 空头收钱（我们是空头）
- 费率 < 0 → 空头付钱
- 用户要求：费率转负不做动作，仅告警
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .clock import FundingGuard, FundingSchedule, now_ts

log = logging.getLogger(__name__)


@dataclass
class FundingLedger:
    """资金费率账本。"""
    entries: list[tuple[int, float, float]] = field(default_factory=list)  # (ts, rate, usdt)
    total_usdt: float = 0.0
    negative_streak: int = 0
    max_negative_streak: int = 0
    last_rate: float = 0.0
    last_ts: int = 0

    def record(self, ts: int, rate: float, usdt: float) -> None:
        self.entries.append((ts, rate, usdt))
        self.total_usdt += usdt
        self.last_rate = rate
        self.last_ts = ts
        if rate < 0:
            self.negative_streak += 1
            self.max_negative_streak = max(self.max_negative_streak, self.negative_streak)
        else:
            self.negative_streak = 0

    @property
    def is_negative(self) -> bool:
        return self.last_rate < 0

    @property
    def annualized_pct(self) -> float:
        """最近 100 期年化（%）。"""
        recent = self.entries[-100:]
        if not recent:
            return 0.0
        total = sum(r for _, r, _ in recent)
        periods_per_day = 6
        days = len(recent) / periods_per_day
        if days <= 0:
            return 0.0
        return total * 100 / days * 365

    def summary(self) -> dict:
        return {
            "total_usdt": self.total_usdt,
            "last_rate_pct": self.last_rate * 100,
            "annualized_pct": self.annualized_pct,
            "negative_streak": self.negative_streak,
            "max_negative_streak": self.max_negative_streak,
            "is_negative": self.is_negative,
            "entries": len(self.entries),
        }


def compute_funding_usdt(
    rate: float, contracts: float, price: float, quanto_multiplier: float
) -> float:
    """计算某期资金费率对账户的影响（USDT，正=收入）。

    空头持仓（size<0）：rate>0 → 收入。
    公式：notional × rate，notional = contracts × quanto_multiplier × price
    """
    notional = abs(contracts) * quanto_multiplier * price
    sign = 1.0 if contracts < 0 else -1.0   # 空头收正费率
    return notional * rate * sign


class FundingManager:
    """资金费率管理：账本 + 守卫 + 结算事件检测。"""

    def __init__(self, cfg, gate_spec=None):
        self.cfg = cfg
        self.ledger = FundingLedger()
        self.guard = FundingGuard(
            FundingSchedule(
                interval_seconds=gate_spec.funding_interval if gate_spec else 14400,
                offset_seconds=gate_spec.funding_offset if gate_spec else 0,
                next_apply_ts=gate_spec.funding_next_apply if gate_spec else 0,
            ),
            buffer_s=cfg.funding.buffer_s,
            post_delay_s=cfg.funding.post_settlement_delay_s,
        )
        self._seen_settlement_ts: set[int] = set()
        self._last_checked_node: int | None = None

    def update_schedule(self, gate_spec) -> None:
        """Gate 合约信息刷新后同步结算节点（funding_next_apply 会变）。"""
        self.guard.schedule = self.guard.schedule.copy_with(
            interval_seconds=gate_spec.funding_interval,
            offset_seconds=gate_spec.funding_offset,
            next_apply_ts=gate_spec.funding_next_apply,
        )

    def is_blocked(self, ts: int | None = None) -> bool:
        return self.guard.is_blocked(ts)

    def next_safe_ts(self, ts: int | None = None) -> int:
        return self.guard.next_safe_ts(ts)

    def describe(self) -> str:
        return self.guard.describe()

    def poll_settlement(
        self,
        gate_adapter,
        contracts: float,
        price: float,
        quanto_multiplier: float,
    ) -> list[tuple[int, float]]:
        """检查是否有新结算，拉取实际结算费率并记入账本。

        返回新增的 (ts, rate) 列表。
        """
        try:
            hist = gate_adapter.funding_rate_latest()
        except Exception as e:  # 网络故障不应中断主循环
            log.warning("拉取资金费率失败: %s", e)
            return []

        new: list[tuple[int, float]] = []
        for ts, rate in hist:
            if ts in self._seen_settlement_ts:
                continue
            self._seen_settlement_ts.add(ts)
            new.append((ts, rate))
            if contracts:
                self.record_settlement(ts, rate, contracts, price, quanto_multiplier)
        new.sort()
        return new

    def record_settlement(
        self, ts: int, rate: float, contracts: float, price: float, quanto_multiplier: float
    ) -> float:
        """记录一期结算，返回该期资金费（USDT）。"""
        usdt = compute_funding_usdt(rate, contracts, price, quanto_multiplier)
        self.ledger.record(ts, rate, usdt)
        log.info(
            "资金费率结算 ts=%s rate=%+.4f%% -> %+.4f USDT (累计 %+.4f)",
            ts, rate * 100, usdt, self.ledger.total_usdt,
        )
        return usdt
