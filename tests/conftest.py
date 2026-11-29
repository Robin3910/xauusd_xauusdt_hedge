"""pytest 共享 fixture。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hedge.adapters.gate_adapter import GateContractSpec  # noqa: E402
from hedge.adapters.mt5_adapter import Mt5Spec  # noqa: E402
from hedge.dual_strategy import DualStrategyConfigView  # noqa: E402
from hedge.strategy import StrategyConfigView  # noqa: E402


@pytest.fixture
def mt5_spec() -> Mt5Spec:
    """实测 XAUUSD 规格（demo 账号）。"""
    return Mt5Spec(
        symbol="XAUUSD", digits=2, point=0.01,
        trade_contract_size=100.0, volume_min=0.01, volume_max=80.0, volume_step=0.01,
        trade_tick_value=1.0, trade_tick_size=0.01, spread=9, filling_mode=2,
        swap_long=-63.74, swap_short=24.65, swap_mode=1,
    )


@pytest.fixture
def gate_spec() -> GateContractSpec:
    """实测 Gate XAU_USDT 规格。"""
    return GateContractSpec(
        name="XAU_USDT", quanto_multiplier=0.0001,
        order_size_min=1, order_size_max=30_000_000, enable_decimal=False,
        leverage_max=100.0, maintenance_rate=0.005,
        maker_fee_rate=-0.000075, taker_fee_rate=0.00075,
        order_price_round=0.01, order_price_deviate=0.03,
        funding_interval=14400, funding_next_apply=1794211200,
        funding_rate=0.0, funding_rate_indicative=0.0, funding_offset=0,
        mark_price=4125.31, last_price=4125.30, index_price=4124.78,
        risk_limit_base=50000.0, risk_limit_max=300_000_000.0, raw={},
    )


@pytest.fixture
def strategy_cfg() -> StrategyConfigView:
    return StrategyConfigView(
        k_z=2.0, k_dev=0.0, s_exec_min=0.0,
        take_profit_usd=0.0, take_profit_z=0.5,
        min_net_profit_usd=0.5, allow_short_only=True, max_tranches=5,
    )


@pytest.fixture
def gc_spec() -> Mt5Spec:
    """GC 腿规格（黄金期货，1 手 = 100 盎司）。"""
    return Mt5Spec(
        symbol="GC", digits=2, point=0.01,
        trade_contract_size=100.0, volume_min=0.01, volume_max=50.0, volume_step=0.01,
        trade_tick_value=1.0, trade_tick_size=0.01, spread=2, filling_mode=2,
        swap_long=0.0, swap_short=0.0, swap_mode=0,
    )


@pytest.fixture
def dual_strategy_cfg() -> DualStrategyConfigView:
    return DualStrategyConfigView(
        k_z=2.0, k_dev=0.0, s_exec_min=0.0,
        take_profit_usd=0.0, take_profit_z=0.5,
        min_net_profit_usd=0.5, allow_short_only=True, max_tranches=5,
    )
