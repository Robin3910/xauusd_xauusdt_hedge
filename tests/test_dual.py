"""双 MT5 方案（GC 空 + XAUUSD 多）的单元测试。"""
from __future__ import annotations

import pytest

from hedge.adapters.mt5_adapter import Mt5Tick
from hedge.config import SizingConfig
from hedge.dual_pricing import (
    DualQuoteAligner,
    build_dual_quote,
    compute_dual_target_oz,
    estimate_dual_costs,
    oz_to_lots,
    split_dual_tranches,
)
from hedge.dual_strategy import (
    DualPositionView,
    DualStrategy,
    Signal,
    State,
)


# --------------------------------------------------------------------------
# 价差计算
# --------------------------------------------------------------------------

def _tick(ts, bid, ask):
    return Mt5Tick(ts=ts, bid=bid, ask=ask, spread=0)


def test_dual_quote_signal_is_short_minus_long():
    q = build_dual_quote(
        _tick(1000, 4100.0, 4100.2),   # GC
        _tick(1000, 4000.0, 4000.4),   # XAUUSD
        1000, 1000,
    )
    assert q.short_mid == pytest.approx(4100.1)
    assert q.long_mid == pytest.approx(4000.2)
    assert q.s_signal == pytest.approx(99.9)
    # 执行价差：卖 GC(bid) 买 XAUUSD(ask)
    assert q.s_exec == pytest.approx(4100.0 - 4000.4)


def test_dual_quote_exec_below_signal():
    """执行价差必然低于信号价差（两边都吃点差）。"""
    q = build_dual_quote(
        _tick(1000, 4100.0, 4100.2),
        _tick(1000, 4000.0, 4000.4),
        1000, 1000,
    )
    assert q.s_exec < q.s_signal


def test_dual_quote_time_skew():
    q = build_dual_quote(
        _tick(1000, 1.0, 1.0), _tick(1003, 1.0, 1.0), 1000, 1003
    )
    assert q.time_skew == pytest.approx(3.0)


# --------------------------------------------------------------------------
# 报价对齐
# --------------------------------------------------------------------------

def test_aligner_rejects_large_skew():
    a = DualQuoteAligner(tolerance_s=3.0, stale_s=5.0)
    q = a.check(1000, 1010, 1000)
    assert not q.ok
    assert "未对齐" in q.reason


def test_aligner_accepts_small_skew():
    a = DualQuoteAligner(tolerance_s=3.0, stale_s=5.0)
    q = a.check(1000, 1002, 1000)
    assert q.ok


def test_aligner_rejects_stale():
    a = DualQuoteAligner(tolerance_s=3.0, stale_s=5.0)
    q = a.check(1000, 1001, 1010)
    assert not q.ok
    assert "陈旧" in q.reason


def test_aligner_rejects_future_timestamp():
    a = DualQuoteAligner(tolerance_s=3.0, stale_s=5.0)
    q = a.check(1010, 1010, 1000)
    assert not q.ok


# --------------------------------------------------------------------------
# 仓位规模
# --------------------------------------------------------------------------

def test_oz_to_lots_rounds_down_to_step(gc_spec):
    # 0.05 手 = 5 盎司（步进 0.01）
    assert oz_to_lots(5.0, gc_spec) == pytest.approx(0.05)
    # 7 盎司 -> 0.07 手
    assert oz_to_lots(7.0, gc_spec) == pytest.approx(0.07)
    # 步进对齐：4.999 盎司 -> 0.04 手
    assert oz_to_lots(4.999, gc_spec) == pytest.approx(0.04)


def test_dual_sizing_takes_min_of_two_legs(gc_spec, mt5_spec):
    cfg = SizingConfig(hard_cap_notional_usd=1_000_000, min_oz=1.0, leg_margin_util=1.0)
    # 空腿 free margin 小 -> 只能承载 1 盎司（leverage 1000, price 4000 -> 4 USD/盎司）
    res = compute_dual_target_oz(
        short_free_margin=4.0, long_free_margin=4_000_000.0, price=4000.0,
        short_spec=gc_spec, long_spec=mt5_spec, cfg=cfg,
        short_leverage=1000, long_leverage=1000,
    )
    assert res.ok
    assert res.actual_oz == pytest.approx(1.0)


def test_dual_sizing_rejects_below_min(gc_spec, mt5_spec):
    cfg = SizingConfig(hard_cap_notional_usd=1_000_000, min_oz=1.0, leg_margin_util=1.0)
    res = compute_dual_target_oz(
        short_free_margin=1.0, long_free_margin=1_000.0, price=4000.0,
        short_spec=gc_spec, long_spec=mt5_spec, cfg=cfg,
        short_leverage=1000, long_leverage=1000,
    )
    assert not res.ok
    assert "小于最小" in res.reason


def test_dual_sizing_respects_hard_cap(gc_spec, mt5_spec):
    cfg = SizingConfig(hard_cap_notional_usd=4000.0, min_oz=1.0, leg_margin_util=1.0)
    res = compute_dual_target_oz(
        short_free_margin=1_000_000.0, long_free_margin=1_000_000.0, price=4000.0,
        short_spec=gc_spec, long_spec=mt5_spec, cfg=cfg,
        short_leverage=1000, long_leverage=1000,
    )
    # 硬上限 4000 USD / 4000 = 1 盎司
    assert res.actual_oz == pytest.approx(1.0)


def test_dual_sizing_dual_cap_ratio(gc_spec, mt5_spec):
    cfg = SizingConfig(
        hard_cap_notional_usd=40_000.0, min_oz=1.0, leg_margin_util=1.0, dual_cap_ratio=0.5
    )
    res = compute_dual_target_oz(
        short_free_margin=1_000_000.0, long_free_margin=1_000_000.0, price=4000.0,
        short_spec=gc_spec, long_spec=mt5_spec, cfg=cfg,
        short_leverage=1000, long_leverage=1000,
    )
    # 40000 * 0.5 / 4000 = 5 盎司
    assert res.actual_oz == pytest.approx(5.0)


def test_dual_sizing_zero_price(gc_spec, mt5_spec):
    cfg = SizingConfig(min_oz=1.0)
    res = compute_dual_target_oz(100, 100, 0.0, gc_spec, mt5_spec, cfg)
    assert not res.ok
    assert "价格无效" in res.reason


# --------------------------------------------------------------------------
# 拆份
# --------------------------------------------------------------------------

def test_split_dual_tranches_respects_min_chunk(gc_spec, mt5_spec):
    chunks = split_dual_tranches(10.0, gc_spec, mt5_spec, 5, 1.0)
    assert len(chunks) == 5
    assert sum(chunks) == pytest.approx(10.0)
    assert all(c >= 1.0 - 1e-9 for c in chunks)


def test_split_dual_tranches_single_when_small(gc_spec, mt5_spec):
    chunks = split_dual_tranches(1.0, gc_spec, mt5_spec, 5, 1.0)
    assert chunks == [pytest.approx(1.0)]


def test_split_dual_tranches_empty(gc_spec, mt5_spec):
    assert split_dual_tranches(0.0, gc_spec, mt5_spec, 5, 1.0) == []


# --------------------------------------------------------------------------
# 成本估算
# --------------------------------------------------------------------------

def test_estimate_dual_costs_counts_both_spreads():
    q = build_dual_quote(
        _tick(1000, 4100.0, 4100.2),
        _tick(1000, 4000.0, 4000.4),
        1000, 1000,
    )
    c = estimate_dual_costs(1.0, q)
    assert c["short_spread"] == pytest.approx(0.2 * 2)
    assert c["long_spread"] == pytest.approx(0.4 * 2)
    assert c["total"] == pytest.approx(1.2)


# --------------------------------------------------------------------------
# 策略状态机
# --------------------------------------------------------------------------

def _sig(z=0.0, dev=0.0, s_signal=0.0, s_exec=0.0, ready=True):
    return Signal(z=z, dev=dev, s_signal=s_signal, s_exec=s_exec,
                  ma=0.0, std=1.0, ready=ready)


def test_dual_strategy_entry_requires_positive_z(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    d = s.check_entry(_sig(z=-2.5))
    assert d.action == "none"
    assert "只做空 GC" in d.reason


def test_dual_strategy_entry_on_high_z(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    d = s.check_entry(_sig(z=2.5, dev=3.0, s_exec=1.0))
    assert d.action == "enter"


def test_dual_strategy_entry_below_threshold(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    d = s.check_entry(_sig(z=1.5))
    assert d.action == "none"
    assert "未达阈值" in d.reason


def test_dual_strategy_no_entry_when_not_ready(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    d = s.check_entry(_sig(z=3.0, ready=False))
    assert d.action == "none"
    assert "指标未就绪" in d.reason


def test_dual_strategy_no_repeat_entry_when_holding(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    d = s.check_entry(_sig(z=3.0))
    assert d.action == "none"
    assert "不重复入场" in d.reason


def test_dual_strategy_exit_requires_profit(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    pos = DualPositionView(short_oz=1.0, long_oz=1.0, unrealized_pnl=-1.0)
    d = s.check_exit(_sig(z=0.1), pos)
    assert d.action == "none"
    assert "<= 0" in d.reason


def test_dual_strategy_exit_on_z_reversion(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    pos = DualPositionView(short_oz=1.0, long_oz=1.0, unrealized_pnl=5.0)
    d = s.check_exit(_sig(z=0.3), pos)
    assert d.action == "exit"


def test_dual_strategy_exit_below_min_profit(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    pos = DualPositionView(short_oz=1.0, long_oz=1.0, unrealized_pnl=0.2)
    d = s.check_exit(_sig(z=0.1), pos)
    assert d.action == "none"
    assert "最小盈利" in d.reason


def test_dual_strategy_exit_by_retrace(dual_strategy_cfg):
    cfg = dual_strategy_cfg
    cfg.take_profit_usd = 2.0
    s = DualStrategy(cfg)
    s.on_position_opened()
    pos = DualPositionView(
        short_oz=1.0, long_oz=1.0, avg_entry_s_signal=100.0, unrealized_pnl=5.0
    )
    d = s.check_exit(_sig(z=1.0, s_exec=97.0), pos)
    assert d.action == "exit"
    assert "价差回撤" in d.reason


def test_dual_strategy_net_profit_subtracts_cost():
    pos = DualPositionView(short_oz=1.0, long_oz=1.0, unrealized_pnl=5.0, cost_paid=2.0)
    assert pos.net_profit == pytest.approx(3.0)


def test_dual_strategy_add_requires_holding(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    d = s.check_add(_sig(z=3.0), DualPositionView(), 0)
    assert d.action == "none"
    assert "非持仓状态" in d.reason


def test_dual_strategy_add_respects_max_tranches(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    d = s.check_add(_sig(z=3.0), DualPositionView(short_oz=1, long_oz=1), 5)
    assert d.action == "none"
    assert "最大份数" in d.reason


def test_dual_strategy_add_when_trending(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    d = s.check_add(_sig(z=3.0), DualPositionView(short_oz=1, long_oz=1), 1)
    assert d.action == "add"


def test_dual_strategy_leg_failure_rolls_back_to_flat(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_enter_planned(1.0)
    assert s.state == State.ARMED
    s.on_leg_failed("boom")
    assert s.state == State.FLAT


def test_dual_strategy_exit_finished_resets(dual_strategy_cfg):
    s = DualStrategy(dual_strategy_cfg)
    s.on_position_opened()
    s.on_exit_started()
    assert s.state == State.EXITING
    s.on_exit_finished()
    assert s.state == State.FLAT
