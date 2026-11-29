"""换算与拆份测试：盎司 <-> MT5 手数 <-> Gate 张数。"""
from __future__ import annotations

from hedge.sizing import (
    compute_target_oz,
    gate_contracts_to_oz,
    mt5_lots_to_oz,
    oz_to_gate_contracts,
    oz_to_mt5_lots,
    split_tranches,
)


class TestOzConversion:
    def test_mt5_lots_roundtrip(self, mt5_spec):
        assert oz_to_mt5_lots(1.0, mt5_spec) == 0.01      # 1 盎司 = 0.01 手
        assert oz_to_mt5_lots(100.0, mt5_spec) == 1.0      # 100 盎司 = 1 手
        assert mt5_lots_to_oz(0.01, mt5_spec) == 1.0

    def test_mt5_rounds_down_to_step(self, mt5_spec):
        # 1.05 盎司 -> 0.0105 手 -> 向下取整到 0.01 手 = 1 盎司
        assert oz_to_mt5_lots(1.05, mt5_spec) == 0.01
        # 1.99 盎司 -> 0.0199 手 -> 0.01 手（向下）
        assert oz_to_mt5_lots(1.99, mt5_spec) == 0.01

    def test_gate_contracts_integer(self, gate_spec):
        assert oz_to_gate_contracts(1.0, gate_spec) == 10000
        assert oz_to_gate_contracts(0.0001, gate_spec) == 1
        assert oz_to_gate_contracts(1.05, gate_spec) == 10500

    def test_gate_rounds_down_never_up(self, gate_spec):
        # 1.00005 盎司 -> 10000.5 张 -> 向下取整 10000，不能超过目标名义
        assert oz_to_gate_contracts(1.00005, gate_spec) == 10000
        assert gate_contracts_to_oz(10000, gate_spec) == 1.0


class TestSplitTranches:
    def test_split_even(self, mt5_spec, gate_spec):
        chunks = split_tranches(5.0, mt5_spec, gate_spec, max_tranches=5, min_oz=1.0)
        assert len(chunks) == 5
        assert all(c >= 1.0 - 1e-9 for c in chunks)
        assert abs(sum(chunks) - 5.0) < 1e-6

    def test_split_respects_max(self, mt5_spec, gate_spec):
        chunks = split_tranches(100.0, mt5_spec, gate_spec, max_tranches=5, min_oz=1.0)
        assert len(chunks) == 5

    def test_split_below_min_returns_empty(self, mt5_spec, gate_spec):
        assert split_tranches(0.5, mt5_spec, gate_spec, 5, 1.0) == []

    def test_split_single_chunk(self, mt5_spec, gate_spec):
        chunks = split_tranches(1.0, mt5_spec, gate_spec, 5, 1.0)
        assert chunks == [1.0]

    def test_split_total_preserved(self, mt5_spec, gate_spec):
        for total in [1.0, 3.0, 7.5, 20.0, 37.3]:
            chunks = split_tranches(total, mt5_spec, gate_spec, 5, 1.0)
            assert abs(sum(chunks) - total) < 1e-6, f"total={total} chunks={chunks}"
            assert all(c >= 1.0 - 1e-9 for c in chunks)


class TestComputeTargetOz:
    class _Cfg:
        hard_cap_notional_usd = 0
        min_oz = 1.0
        max_tranches = 5
        gate_equity_util = 0.5
        gate_leverage = 2.0
        mt5_margin_util = 0.5
        margin_buffer = 0.3

    def test_bounded_by_mt5(self, mt5_spec, gate_spec):
        # MT5 free margin 很少 -> 受 MT5 限制
        r = compute_target_oz(1_000_000, 100.0, 4121.0, gate_spec, mt5_spec, self._Cfg)
        assert r.actual_oz <= 100.0 / 4.12 * 0.5

    def test_bounded_by_gate(self, mt5_spec, gate_spec):
        # MT5 资金无限 -> 受 Gate 限制（可用保证金 × 杠杆 / 价格）
        r = compute_target_oz(1000.0, 10_000_000.0, 4121.0, gate_spec, mt5_spec, self._Cfg)
        gate_oz = 1000.0 * 0.5 * 0.7 * 2.0 / 4121.0
        assert r.oz <= gate_oz + 1e-9

    def test_gate_formula_is_margin_based(self, mt5_spec, gate_spec):
        # 1000 USDT 权益在 2x 杠杆下只能承载 ~0.17 盎司（低于最小 1 盎司 -> 不可开仓）
        r = compute_target_oz(1000.0, 10_000_000.0, 4121.0, gate_spec, mt5_spec, self._Cfg)
        assert abs(r.oz - 1000.0 * 0.5 * 0.7 * 2.0 / 4121.0) < 1e-9
        assert not r.ok

    def test_hard_cap_applies(self, mt5_spec, gate_spec):
        class Cfg(self._Cfg):
            hard_cap_notional_usd = 4121.0  # 1 盎司名义

        r = compute_target_oz(1_000_000, 1_000_000.0, 4121.0, gate_spec, mt5_spec, Cfg)
        assert r.oz <= 1.0 + 1e-9

    def test_too_small_returns_not_ok(self, mt5_spec, gate_spec):
        r = compute_target_oz(1.0, 1.0, 4121.0, gate_spec, mt5_spec, self._Cfg)
        assert not r.ok
        assert "最小" in r.reason

    def test_residual_is_zero_when_aligned(self, mt5_spec, gate_spec):
        r = compute_target_oz(100_000.0, 100_000.0, 4121.0, gate_spec, mt5_spec, self._Cfg)
        assert r.residual_oz < 1e-6
        assert r.ok
