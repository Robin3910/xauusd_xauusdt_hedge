"""指标测试：滚动统计与 bar 聚合。"""
from __future__ import annotations

from hedge.indicators import BarAggregator, RollingStats


class TestRollingStats:
    def test_not_ready_under_window(self):
        r = RollingStats(10)
        for i in range(9):
            r.add(float(i))
        assert not r.full
        assert not r.state(5.0).ready

    def test_ready_at_window(self):
        r = RollingStats(10)
        for i in range(10):
            r.add(float(i))
        assert r.full
        assert r.state(5.0).ready

    def test_mean_and_std(self):
        r = RollingStats(4)
        for v in [1.0, 2.0, 3.0, 4.0]:
            r.add(v)
        assert abs(r.mean - 2.5) < 1e-9
        assert abs(r.std - 1.1180339887498949) < 1e-9

    def test_z_score(self):
        r = RollingStats(50)
        for v in [1.0, 2.0, 3.0, 4.0, 5.0]:
            r.add(v)
        st = r.state(5.0)
        assert st.std > 0
        expected = (5.0 - st.ma) / st.std
        assert abs(st.z - expected) < 1e-9

    def test_sliding_window_drops_old(self):
        r = RollingStats(3)
        for v in [1.0, 2.0, 3.0, 10.0]:
            r.add(v)
        assert r.count == 3
        assert abs(r.mean - 5.0) < 1e-9   # (2+3+10)/3

    def test_unusable_when_std_zero(self):
        r = RollingStats(10)
        for _ in range(10):
            r.add(5.0)
        st = r.state(5.0)
        assert not st.usable


class TestBarAggregator:
    def test_aggregates_into_bars(self):
        agg = BarAggregator(bar_seconds=900)
        agg.add("s", 1000, 1.0)
        agg.add("s", 1100, 2.0)
        agg.add("s", 1900, 3.0)   # 跨到 1800 这个 bar
        assert len(agg.completed) == 1
        assert agg.completed[0][0] == 900

    def test_tick_flushes_boundary(self):
        agg = BarAggregator(bar_seconds=60)
        agg.add("s", 100, 1.0)
        agg.tick()
        assert len(agg.completed) == 0
        agg.add("s", 200, 2.0)
        agg.tick()
        assert len(agg.completed) == 1

    def test_bar_start_alignment(self):
        agg = BarAggregator(bar_seconds=900)
        agg.add("s", 1234, 1.0)
        agg.tick()
        assert agg._bar_ts % 900 == 0
