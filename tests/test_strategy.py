"""状态机测试：入场/出场/加仓判定。"""
from __future__ import annotations

from hedge.strategy import PositionView, Signal, State, Strategy


def sig(z: float, dev: float = 0.0, s_signal: float = 0.0, s_exec: float = 0.0,
        ready: bool = True) -> Signal:
    return Signal(z=z, dev=dev, s_signal=s_signal, s_exec=s_exec,
                  ma=0.0, std=1.0, ready=ready)


class TestEntry:
    def test_enters_when_z_high(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        d = s.check_entry(sig(z=2.5, dev=3.0, s_exec=5.0))
        assert d.action == "enter"

    def test_no_entry_below_threshold(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        d = s.check_entry(sig(z=1.5))
        assert d.action == "none"
        assert "未达阈值" in d.reason

    def test_rejects_negative_z_single_direction(self, strategy_cfg):
        """只做空永续：z<0 永续偏便宜，不开仓。"""
        s = Strategy(strategy_cfg)
        d = s.check_entry(sig(z=-2.5, dev=-3.0))
        assert d.action == "none"
        assert "只做空永续" in d.reason

    def test_rejects_when_not_ready(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        d = s.check_entry(sig(z=5.0, ready=False))
        assert d.action == "none"
        assert "样本不足" in d.reason

    def test_rejects_below_s_exec_floor(self, strategy_cfg):
        strategy_cfg.s_exec_min = 2.0
        s = Strategy(strategy_cfg)
        d = s.check_entry(sig(z=3.0, s_exec=1.0))
        assert d.action == "none"
        assert "低于地板" in d.reason

    def test_rejects_below_k_dev(self, strategy_cfg):
        strategy_cfg.k_dev = 2.0
        s = Strategy(strategy_cfg)
        d = s.check_entry(sig(z=3.0, dev=1.0))
        assert d.action == "none"
        assert "绝对偏离" in d.reason

    def test_no_double_entry(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        s.on_position_opened()
        d = s.check_entry(sig(z=5.0))
        assert d.action == "none"
        assert "不重复入场" in d.reason


class TestExit:
    def _holding(self, s: Strategy):
        s.on_position_opened()
        assert s.state == State.HOLDING

    def test_no_exit_when_not_profitable(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        self._holding(s)
        pos = PositionView.for_test(gate_oz=10, mt5_oz=10, net_profit=0.0)
        d = s.check_exit(sig(z=0.1), pos)
        assert d.action == "none"

    def test_no_exit_when_profit_below_min(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        self._holding(s)
        pos = PositionView.for_test(gate_oz=10, mt5_oz=10, net_profit=0.2)
        d = s.check_exit(sig(z=0.1), pos)
        assert d.action == "none"
        assert "最小盈利" in d.reason

    def test_exit_when_z_reverted_and_profitable(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        self._holding(s)
        pos = PositionView.for_test(gate_oz=10, mt5_oz=10, net_profit=5.0)
        d = s.check_exit(sig(z=0.2), pos)
        assert d.action == "exit"
        assert "止盈" in d.reason

    def test_exit_on_price_retrace(self, strategy_cfg):
        strategy_cfg.take_profit_usd = 2.0
        strategy_cfg.take_profit_z = 0.0  # 关闭 z 条件
        s = Strategy(strategy_cfg)
        self._holding(s)
        pos = PositionView.for_test(gate_oz=10, mt5_oz=10, avg_entry_s_signal=8.0, net_profit=5.0)
        d = s.check_exit(sig(z=1.0, s_exec=5.0), pos)
        assert d.action == "exit"
        assert "回撤" in d.reason

    def test_holds_when_no_conditions_met(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        self._holding(s)
        pos = PositionView.for_test(gate_oz=10, mt5_oz=10, avg_entry_s_signal=8.0, net_profit=5.0)
        d = s.check_exit(sig(z=1.9, s_exec=7.5), pos)
        assert d.action == "none"
        assert "继续持有" in d.reason


class TestAdd:
    def test_adds_when_deviation_extremes(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        s.on_position_opened()
        d = s.check_add(sig(z=2.5), PositionView(gate_oz=10, mt5_oz=10), used_tranches=1)
        assert d.action == "add"

    def test_no_add_below_threshold(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        s.on_position_opened()
        d = s.check_add(sig(z=1.0), PositionView(gate_oz=10, mt5_oz=10), used_tranches=1)
        assert d.action == "none"

    def test_no_add_when_max_tranches(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        s.on_position_opened()
        d = s.check_add(sig(z=5.0), PositionView(gate_oz=10, mt5_oz=10), used_tranches=5)
        assert d.action == "none"
        assert "最大份数" in d.reason

    def test_no_add_in_flat(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        d = s.check_add(sig(z=5.0), PositionView(), used_tranches=0)
        assert d.action == "none"


class TestStateTransitions:
    def test_rollback_returns_to_flat(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        s.on_enter_planned(1.0)
        assert s.state == State.ARMED
        d = s.on_leg_failed("MT5 失败")
        assert s.state == State.FLAT
        assert d.action == "none"

    def test_exit_finished_clears(self, strategy_cfg):
        s = Strategy(strategy_cfg)
        s.on_position_opened()
        s.on_exit_started()
        assert s.state == State.EXITING
        s.on_exit_finished()
        assert s.state == State.FLAT
