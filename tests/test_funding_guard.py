"""资金费率节点守卫测试。"""
from __future__ import annotations

from hedge.clock import FundingGuard, FundingSchedule


def sched(next_apply: int = 1_794_211_200, interval: int = 14400, offset: int = 0):
    return FundingSchedule(interval_seconds=interval, offset_seconds=offset, next_apply_ts=next_apply)


class TestFundingSchedule:
    def test_nodes_are_interval_spaced(self):
        s = sched()
        nodes = s.nodes(count=10, now=1_794_211_200)
        assert len(nodes) == 10
        diffs = {nodes[i + 1] - nodes[i] for i in range(len(nodes) - 1)}
        assert diffs == {14400}

    def test_nodes_hit_utc_4h_marks(self):
        s = sched()
        nodes = s.nodes(count=20, now=1_794_211_200)
        hours = {int(n % 86400 // 3600) for n in nodes}
        assert hours == {0, 4, 8, 12, 16, 20}

    def test_seconds_to_next(self):
        s = sched()
        d = s.seconds_to_next(1_794_211_200)
        assert 0 < d <= 14400

    def test_last_settled(self):
        s = sched()
        now = 1_794_211_200
        last = s.last_settled(now)
        assert last is not None and last <= now
        assert now - last < 14400


class TestFundingGuard:
    def test_blocks_exactly_on_node(self):
        s = sched()
        g = FundingGuard(s, buffer_s=120, post_delay_s=30)
        node = s.nodes(count=5, now=1_794_211_200)[-1]
        assert g.is_blocked(node)

    def test_blocks_before_node(self):
        s = sched()
        g = FundingGuard(s, buffer_s=120, post_delay_s=30)
        node = s.nodes(count=5, now=1_794_211_200)[-1]
        assert g.is_blocked(node - 100)
        assert g.is_blocked(node - 119)

    def test_allows_outside_buffer(self):
        s = sched()
        g = FundingGuard(s, buffer_s=120, post_delay_s=30)
        node = s.nodes(count=5, now=1_794_211_200)[-1]
        assert not g.is_blocked(node - 200)
        assert not g.is_blocked(node - 121)

    def test_blocks_post_settlement_window(self):
        """节点后 post_delay_s 内算危险（结算竞态）。

        注意：node+60 仍在 120s buffer 内，因此同样被阻止——
        这正是期望行为（缓冲区覆盖节点前后各 120 秒）。
        """
        s = sched()
        g = FundingGuard(s, buffer_s=120, post_delay_s=30)
        node = s.nodes(count=5, now=1_794_211_200)[-1]
        assert g.is_blocked(node + 10)
        assert g.is_blocked(node + 60)     # 仍在 buffer 内
        assert not g.is_blocked(node + 121)  # 超出 buffer
        assert not g.is_blocked(node + 200)

    def test_next_safe_ts_is_safe(self):
        s = sched()
        g = FundingGuard(s, buffer_s=120, post_delay_s=30)
        node = s.nodes(count=5, now=1_794_211_200)[-1]
        safe = g.next_safe_ts(node)
        assert not g.is_blocked(safe)
        assert safe > node

    def test_far_from_node_allowed(self):
        s = sched()
        g = FundingGuard(s, buffer_s=120, post_delay_s=30)
        node = s.nodes(count=5, now=1_794_211_200)[-1]
        assert not g.is_blocked(node + 7200)
