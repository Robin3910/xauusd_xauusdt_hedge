"""仓位规模计算：盎司 <-> MT5 手数 <-> Gate 张数 + 动态保证金约束。

内部统一计量单位：盎司（OZ）。

换算链：
  Gate 张数 = OZ / 0.0001   （整数，enable_decimal=false）
  MT5 手数  = OZ / 100      （步进 0.01）

最小可对冲粒度 = 1 盎司（MT5 volume_min=0.01 手 约束）。

动态上限：
  Gate 可承载名义 = Gate 权益 × gate_equity_util × (1 - margin_buffer)
  MT5 可承载名义 = MT5 free_margin / 每盎司保证金 × mt5_margin_util
  最终 = min(两者, hard_cap)
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .adapters.gate_adapter import GateContractSpec
from .adapters.mt5_adapter import Mt5Spec


@dataclass
class SizingResult:
    oz: float                    # 目标盎司数
    mt5_lots: float              # MT5 手数
    gate_contracts: int          # Gate 张数
    actual_oz: float             # 取整后的实际对冲盎司数
    residual_oz: float           # 残差（未能对冲的部分）
    gate_notional: float
    mt5_notional: float
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.actual_oz > 0 and self.residual_oz < 1e-6

    @property
    def leg_exposure_oz(self) -> float:
        return abs(self.actual_oz - self.residual_oz)


def oz_to_mt5_lots(oz: float, spec: Mt5Spec) -> float:
    """盎司 -> MT5 手数，向下取整到 volume_step 的整数倍。"""
    raw = oz / spec.trade_contract_size
    step = spec.volume_step or 0.01
    lots = math.floor(raw / step + 1e-9) * step
    return round(lots, 8)


def mt5_lots_to_oz(lots: float, spec: Mt5Spec) -> float:
    return lots * spec.trade_contract_size


def oz_to_gate_contracts(oz: float, gate: GateContractSpec) -> int:
    """盎司 -> Gate 张数，整数（向下取整，保证不超出目标）。"""
    n = oz / gate.quanto_multiplier
    if gate.enable_decimal:
        return round(n, 1)
    return int(n)


def gate_contracts_to_oz(contracts: float, gate: GateContractSpec) -> float:
    return contracts * gate.quanto_multiplier


def mt5_margin_per_oz(spec: Mt5Spec, price: float, leverage: int | None = None) -> float:
    """每盎司所需保证金（USD）。

    实测：XAUUSD 4.12 USD/盎司（1:1000 杠杆）。
    注意 broker 可能按 tick value / 杠杆 / 价格 三者关系计算，
    这里用与 broker 一致的近似：notional / leverage。
    """
    lev = leverage or 1000
    return price / lev


def compute_target_oz(
    gate_equity: float,
    mt5_free_margin: float,
    price: float,
    gate_spec: GateContractSpec,
    mt5_spec: Mt5Spec,
    cfg,
    mt5_leverage: int | None = None,
) -> SizingResult:
    """计算目标总名义（盎司）。

    Gate 侧：可用保证金 = 权益 × 利用率 × (1 - 缓冲)，可承载盎司 =
    可用保证金 / 每盎司保证金（每盎司保证金 = 价格 / 杠杆）。
    """
    if price <= 0:
        return SizingResult(0.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, "价格无效")
    # Gate 侧（isolated：每盎司保证金 = 价格/杠杆）
    gate_margin_avail = gate_equity * cfg.gate_equity_util * (1.0 - cfg.margin_buffer)
    gate_oz = gate_margin_avail * max(cfg.gate_leverage, 1.0) / price
    # 实际杠杆上限：名义 ≤ 权益 × gate_max_actual_leverage（决定爆仓距离）
    actual_lev_cap = getattr(cfg, "gate_max_actual_leverage", 0.0)
    if actual_lev_cap > 0:
        gate_oz = min(gate_oz, gate_equity * actual_lev_cap / price)
    # MT5 侧：free margin × 利用率 / 每盎司保证金 = 可承载盎司
    m_per_oz = mt5_margin_per_oz(mt5_spec, price, mt5_leverage)
    mt5_oz = (mt5_free_margin * cfg.mt5_margin_util) / m_per_oz if m_per_oz > 0 else 0.0

    oz = min(gate_oz, mt5_oz)

    # 硬上限
    if cfg.hard_cap_notional_usd > 0:
        oz = min(oz, cfg.hard_cap_notional_usd / price)

    # 最小粒度
    min_oz = max(cfg.min_oz, mt5_spec.min_oz, gate_spec.min_oz)
    if oz < min_oz:
        return SizingResult(
            oz=oz, mt5_lots=0.0, gate_contracts=0, actual_oz=0.0,
            residual_oz=0.0, gate_notional=0.0, mt5_notional=0.0,
            reason=f"可用名义 {oz:.4f} OZ 小于最小 {min_oz:.2f} OZ",
        )

    # 取整到两边都合法
    lots = oz_to_mt5_lots(oz, mt5_spec)
    mt5_oz = mt5_lots_to_oz(lots, mt5_spec)
    contracts = oz_to_gate_contracts(min(oz, mt5_oz), gate_spec)
    gate_oz = gate_contracts_to_oz(contracts, gate_spec)

    # 实际对冲量取两腿较小者
    actual_oz = min(mt5_oz, gate_oz)
    residual = max(mt5_oz, gate_oz) - actual_oz

    return SizingResult(
        oz=oz,
        mt5_lots=lots,
        gate_contracts=contracts,
        actual_oz=actual_oz,
        residual_oz=residual,
        gate_notional=gate_oz * price,
        mt5_notional=mt5_oz * price,
        reason="ok",
    )


def split_tranches(
    total_oz: float,
    mt5_spec: Mt5Spec,
    gate_spec: GateContractSpec,
    max_tranches: int,
    min_oz: float,
) -> list[float]:
    """把总盎司拆成 N 份，每份都是两边都合法可下单的量。

    约束：
    - 每份 >= 最小可对冲粒度（通常 1 盎司，受 MT5 volume_min 约束）
    - Gate 张数必须是整数
    """
    if total_oz <= 0:
        return []
    min_chunk = max(min_oz, mt5_spec.min_oz, gate_spec.min_oz)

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
        # 保证剩余量够下一份
        if remaining - chunk < (left - 1) * min_chunk:
            chunk = remaining - (left - 1) * min_chunk
        if chunk < min_chunk - 1e-9:
            break
        chunks.append(round(chunk, 8))
        remaining = round(remaining - chunk, 8)

    if remaining > min_chunk * 0.5 and chunks:
        chunks[-1] = round(chunks[-1] + remaining, 8)
    return chunks
