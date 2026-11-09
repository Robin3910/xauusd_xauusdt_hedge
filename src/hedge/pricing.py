"""价差计算与报价对齐。

关键概念：
- S_signal = Gate_mark − MT5_mid      （信号价差，用于统计偏离）
- S_exec   = Gate_bid − MT5_ask       （执行价差，用于真实成交判定）

MT5 tick 的 time 是 Unix 时间戳（UTC 语义），不受 broker K线时区偏移影响。
实时对齐要求 |Δt| <= tolerance，否则视为报价陈旧。
"""
from __future__ import annotations

from dataclasses import dataclass

from .adapters.gate_adapter import GateContractSpec
from .adapters.mt5_adapter import Mt5Tick


@dataclass
class Quote:
    """一次对齐后的双边报价快照。"""
    ts: int                  # 对齐后的时间戳（取较早的一边，更保守）
    mt5_bid: float
    mt5_ask: float
    mt5_ts: int
    gate_mark: float
    gate_bid: float
    gate_ask: float
    gate_index: float
    gate_ts: int
    gate_maker_fee: float
    gate_taker_fee: float
    mt5_spread: float

    @property
    def mt5_mid(self) -> float:
        return (self.mt5_bid + self.mt5_ask) / 2.0

    @property
    def s_signal(self) -> float:
        """信号价差：永续贵于现货为正。"""
        return self.gate_mark - self.mt5_mid

    @property
    def s_exec(self) -> float:
        """执行价差：卖永续(bid) 买现货(ask)。"""
        return self.gate_bid - self.mt5_ask

    @property
    def time_skew(self) -> float:
        """两边报价时间差（秒），正=gate 更新。"""
        return float(self.gate_ts - self.mt5_ts)

    @property
    def spread_pct(self) -> float:
        return self.s_signal / self.mt5_mid * 100.0 if self.mt5_mid else 0.0

    def oz_notional(self, oz: float) -> float:
        """给定盎司数的名义价值（USD）。"""
        return oz * self.mt5_mid


@dataclass
class QuoteQuality:
    ok: bool
    reason: str = ""
    skew: float = 0.0


class QuoteAligner:
    """检查双边报价是否新鲜且对齐。"""

    def __init__(self, tolerance_s: float = 2.0, stale_s: float = 5.0):
        self.tolerance_s = tolerance_s
        self.stale_s = stale_s

    def check(self, mt5_ts: int, gate_ts: int, now_ts: int) -> QuoteQuality:
        """检查双边报价是否新鲜且对齐。

        MT5 tick 时间戳已由 ServerClock 换算为 UTC。
        允许 gate_ts 略领先于 mt5_ts（gate_ts 用本地时钟，MT5 feed 有延迟）。
        """
        skew = float(gate_ts - mt5_ts)
        if skew > self.tolerance_s:
            return QuoteQuality(False, f"Gate 报价领先 MT5 {skew:+.2f}s，未对齐", skew)
        if skew < -self.tolerance_s * 5:
            return QuoteQuality(False, f"MT5 报价落后 Gate {skew:+.2f}s，未对齐", skew)
        mt5_age = now_ts - mt5_ts
        gate_age = now_ts - gate_ts
        if mt5_age > self.stale_s:
            return QuoteQuality(False, f"MT5 报价陈旧 {mt5_age:.1f}s", skew)
        if gate_age > self.stale_s:
            return QuoteQuality(False, f"Gate 报价陈旧 {gate_age:.1f}s", skew)
        if mt5_age < -2 or gate_age < -2:
            return QuoteQuality(False, "报价时间超前于本地时钟", skew)
        return QuoteQuality(True, "", skew)


def build_quote(
    mt5_tick: Mt5Tick,
    gate_spec: GateContractSpec,
    gate_ts: int,
    order_book: dict | None = None,
) -> Quote:
    """组装双边报价。

    Gate 的 order_book 不带时间戳，用合约信息里的 mark_price/last_price 配本地时间。
    """
    if order_book:
        bids = order_book.get("bids") or []
        asks = order_book.get("asks") or []
        gate_bid = float(bids[0]["p"]) if bids else gate_spec.last_price
        gate_ask = float(asks[0]["p"]) if asks else gate_spec.last_price
    else:
        gate_bid = gate_spec.last_price
        gate_ask = gate_spec.last_price

    return Quote(
        ts=min(mt5_tick.ts, gate_ts),
        mt5_bid=mt5_tick.bid,
        mt5_ask=mt5_tick.ask,
        mt5_ts=mt5_tick.ts,
        gate_mark=gate_spec.mark_price,
        gate_bid=gate_bid,
        gate_ask=gate_ask,
        gate_index=gate_spec.index_price,
        gate_ts=gate_ts,
        gate_maker_fee=gate_spec.maker_fee_rate,
        gate_taker_fee=gate_spec.taker_fee_rate,
        mt5_spread=mt5_tick.ask - mt5_tick.bid,
    )


def estimate_costs(
    oz: float,
    price: float,
    quote: Quote,
    maker: bool = True,
    mt5_fee_per_oz: float = 0.0,
) -> dict[str, float]:
    """估算单次往返的成本（USD）。

    Gate: maker 费率为负（返佣），taker 为正
    MT5: 点差成本 + 可选佣金（用户账号免息但可能有佣金，需确认）
    """
    gate_fee_rate = quote.gate_maker_fee if maker else quote.gate_taker_fee
    gate_fee = abs(oz) * price * gate_fee_rate * 2  # 双边
    mt5_spread_cost = abs(oz) * quote.mt5_spread * 2  # 往返吃两次点差
    mt5_commission = abs(oz) * price * mt5_fee_per_oz * 2
    total = gate_fee + mt5_spread_cost + mt5_commission
    return {
        "gate_fee": gate_fee,
        "mt5_spread": mt5_spread_cost,
        "mt5_commission": mt5_commission,
        "total": total,
    }
