"""双 MT5 腿的价差计算、报价对齐与仓位规模。

与 pricing.py（Gate × MT5）的区别：
- 两边都是 MT5 合约，没有标记价/订单簿的概念，直接用 bid/ask
- S_signal = short_leg_mid − long_leg_mid   （做空腿贵于做多腿为正）
- S_exec   = short_leg_bid − long_leg_ask   （卖空腿/买多腿的实际执行价差）
- 没有资金费率，因此出场只靠价差收敛

方向约定（与用户确认的一致，单向）：
    只做空 short_leg（GC）+ 做多 long_leg（XAUUSD）
    即 S_signal 偏高（GC 相对贵）时入场，价差收敛获利。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .adapters.mt5_adapter import Mt5Spec, Mt5Tick


@dataclass
class DualQuote:
    """一次对齐后的双腿报价快照。"""

    ts: int                  # 对齐后的时间戳（取较早的一边）
    short_bid: float         # 做空腿（GC）bid
    short_ask: float         # 做空腿（GC）ask
    short_ts: int
    long_bid: float          # 做多腿（XAUUSD）bid
    long_ask: float          # 做多腿（XAUUSD）ask
    long_ts: int
    short_spread: float
    long_spread: float

    @property
    def short_mid(self) -> float:
        return (self.short_bid + self.short_ask) / 2.0

    @property
    def long_mid(self) -> float:
        return (self.long_bid + self.long_ask) / 2.0

    @property
    def s_signal(self) -> float:
        """信号价差：做空腿贵于做多腿为正。"""
        return self.short_mid - self.long_mid

    @property
    def s_exec(self) -> float:
        """执行价差：卖空腿(bid) 买多腿(ask)。"""
        return self.short_bid - self.long_ask

    @property
    def time_skew(self) -> float:
        """两腿报价时间差（秒），正=long_leg 更新。"""
        return float(self.long_ts - self.short_ts)

    @property
    def spread_pct(self) -> float:
        return self.s_signal / self.long_mid * 100.0 if self.long_mid else 0.0

    def notional(self, oz: float) -> float:
        return oz * self.long_mid


@dataclass
class QuoteQuality:
    ok: bool
    reason: str = ""
    skew: float = 0.0


class DualQuoteAligner:
    """检查两腿报价是否新鲜且互相对齐。

    两个 MT5 终端的时间戳都是 broker 服务器时间，各自独立估算 UTC 偏移。
    偏移估计有误差，因此容差比 Gate 场景略宽。
    """

    def __init__(self, tolerance_s: float = 3.0, stale_s: float = 5.0):
        self.tolerance_s = tolerance_s
        self.stale_s = stale_s

    def check(self, short_ts: int, long_ts: int, now_ts: int) -> QuoteQuality:
        skew = float(long_ts - short_ts)
        if abs(skew) > self.tolerance_s:
            return QuoteQuality(
                False, f"两腿报价未对齐（long-short={skew:+.2f}s > {self.tolerance_s:.1f}s）", skew
            )
        short_age = now_ts - short_ts
        long_age = now_ts - long_ts
        if short_age > self.stale_s:
            return QuoteQuality(False, f"做空腿报价陈旧 {short_age:.1f}s", skew)
        if long_age > self.stale_s:
            return QuoteQuality(False, f"做多腿报价陈旧 {long_age:.1f}s", skew)
        if short_age < -2 or long_age < -2:
            return QuoteQuality(False, "报价时间超前于本地时钟", skew)
        return QuoteQuality(True, "", skew)


def build_dual_quote(
    short_tick: Mt5Tick,
    long_tick: Mt5Tick,
    short_utc_ts: int,
    long_utc_ts: int,
) -> DualQuote:
    """组装双腿报价。"""
    return DualQuote(
        ts=min(short_utc_ts, long_utc_ts),
        short_bid=short_tick.bid,
        short_ask=short_tick.ask,
        short_ts=short_utc_ts,
        long_bid=long_tick.bid,
        long_ask=long_tick.ask,
        long_ts=long_utc_ts,
        short_spread=short_tick.ask - short_tick.bid,
        long_spread=long_tick.ask - long_tick.bid,
    )


# --------------------------------------------------------------------------
# 仓位规模
# --------------------------------------------------------------------------

@dataclass
class DualSizingResult:
    oz: float                    # 目标盎司数
    short_lots: float            # 做空腿手数（GC）
    long_lots: float             # 做多腿手数（XAUUSD）
    actual_oz: float             # 取整后的实际对冲盎司数
    residual_oz: float           # 残差（未能对冲的部分）
    short_notional: float
    long_notional: float
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.actual_oz > 0 and self.residual_oz < 1e-6


def oz_to_lots(oz: float, spec: Mt5Spec) -> float:
    """盎司 -> MT5 手数，向下取整到 volume_step 的整数倍。"""
    raw = oz / spec.trade_contract_size
    step = spec.volume_step or 0.01
    lots = math.floor(raw / step + 1e-9) * step
    return round(lots, 8)


def lots_to_oz(lots: float, spec: Mt5Spec) -> float:
    return lots * spec.trade_contract_size


def margin_per_oz(spec: Mt5Spec, price: float, leverage: int | None = None) -> float:
    """每盎司所需保证金（USD）。broker 口径近似：notional / leverage。"""
    lev = leverage or 1000
    return price / lev


def compute_dual_target_oz(
    short_free_margin: float,
    long_free_margin: float,
    price: float,
    short_spec: Mt5Spec,
    long_spec: Mt5Spec,
    cfg,
    short_leverage: int | None = None,
    long_leverage: int | None = None,
) -> DualSizingResult:
    """计算双 MT5 方案的目标对冲盎司数。

    两条腿各自受 free margin 约束，取两者较小值，再受硬上限约束。
    与 Gate 方案不同：这里没有杠杆/爆仓维度的约束，只看保证金与硬上限。
    """
    if price <= 0:
        return DualSizingResult(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "价格无效")

    util = getattr(cfg, "leg_margin_util", 0.5)
    m_short = margin_per_oz(short_spec, price, short_leverage)
    m_long = margin_per_oz(long_spec, price, long_leverage)

    short_oz = (short_free_margin * util) / m_short if m_short > 0 else 0.0
    long_oz = (long_free_margin * util) / m_long if m_long > 0 else 0.0

    oz = min(short_oz, long_oz)

    cap = getattr(cfg, "hard_cap_notional_usd", 0.0)
    if cap > 0:
        cap_ratio = getattr(cfg, "dual_cap_ratio", 1.0)
        oz = min(oz, cap * cap_ratio / price)

    min_oz = max(
        getattr(cfg, "min_oz", 1.0),
        short_spec.min_oz,
        long_spec.min_oz,
    )
    if oz < min_oz:
        return DualSizingResult(
            oz, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
            reason=(
                f"可用名义 {oz:.4f} OZ 小于最小 {min_oz:.2f} OZ "
                f"(short {short_oz:.2f} / long {long_oz:.2f})"
            ),
        )

    # 两腿分别取整到合法手数，实际对冲量取两腿较小者
    short_lots = oz_to_lots(oz, short_spec)
    long_lots = oz_to_lots(oz, long_spec)
    short_oz = lots_to_oz(short_lots, short_spec)
    long_oz = lots_to_oz(long_lots, long_spec)

    actual_oz = min(short_oz, long_oz)
    residual = max(short_oz, long_oz) - actual_oz

    return DualSizingResult(
        oz=oz,
        short_lots=short_lots,
        long_lots=long_lots,
        actual_oz=actual_oz,
        residual_oz=residual,
        short_notional=short_oz * price,
        long_notional=long_oz * price,
        reason="ok",
    )


def split_dual_tranches(
    total_oz: float,
    short_spec: Mt5Spec,
    long_spec: Mt5Spec,
    max_tranches: int,
    min_oz: float,
) -> list[float]:
    """把总盎司拆成 N 份，每份两腿都合法可下单。"""
    if total_oz <= 0:
        return []
    min_chunk = max(min_oz, short_spec.min_oz, long_spec.min_oz)

    n = max(1, min(max_tranches, int(total_oz // min_chunk) or 1))
    raw = total_oz / n

    chunks: list[float] = []
    remaining = total_oz
    for i in range(n):
        left = n - i
        if left == 1:
            chunk = remaining
        else:
            chunk = math.floor(raw / min_chunk) * min_chunk
            if chunk <= 0:
                chunk = min_chunk
        if remaining - chunk < (left - 1) * min_chunk:
            chunk = remaining - (left - 1) * min_chunk
        if chunk < min_chunk - 1e-9:
            break
        chunks.append(round(chunk, 8))
        remaining = round(remaining - chunk, 8)

    if remaining > min_chunk * 0.5 and chunks:
        chunks[-1] = round(chunks[-1] + remaining, 8)
    return chunks


def estimate_dual_costs(oz: float, quote: DualQuote, mt5_fee_pct: float = 0.0) -> dict[str, float]:
    """估算单次往返成本（USD）。

    双 MT5 方案没有交易所手续费（broker 通常不收 commission），
    成本主要是两边各吃一次点差。
    """
    short_spread_cost = oz * quote.short_spread * 2
    long_spread_cost = oz * quote.long_spread * 2
    commission = oz * quote.long_mid * mt5_fee_pct * 2 * 2
    return {
        "short_spread": short_spread_cost,
        "long_spread": long_spread_cost,
        "commission": commission,
        "total": short_spread_cost + long_spread_cost + commission,
    }
