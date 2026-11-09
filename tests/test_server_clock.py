"""broker 服务器时钟偏移测试。

实测发现（2026-11-09）：
- MT5 的 tick.time 与 K 线时间戳都是 broker 服务器时间，不是 UTC
- 当前账号偏移 +7200 秒（GMT+2），且会随夏令时切换
- 不做换算会导致双边报价永远"不对齐"，引擎静默停摆
"""
from __future__ import annotations

from hedge.adapters.mt5_adapter import ServerClock


class TestServerClock:
    def test_detects_plus_2h(self):
        c = ServerClock()
        local = 1_794_199_386
        server = local + 7200
        offset = c.update(server, local)
        assert offset == 7200

    def test_detects_plus_3h(self):
        c = ServerClock()
        local = 1_794_199_386
        offset = c.update(local + 10800, local)
        assert offset == 10800

    def test_snaps_to_quarter_hour(self):
        """GMT+5:30 这类偏移应吸附到最近的 15 分钟。"""
        c = ServerClock()
        local = 1_794_199_386
        offset = c.update(local + 19800, local)   # +5.5h
        assert offset == 19800

    def test_utc_conversion_roundtrip(self):
        c = ServerClock()
        local = 1_794_199_386
        c.update(local + 7200, local)
        server = 1_794_200_000
        utc = c.to_utc(server)
        assert utc == server - 7200
        assert c.from_utc(utc) == server

    def test_dst_jump_switches_immediately(self):
        """夏令时切换（+3h -> +2h）应立即跟上，而不是缓慢滑动。"""
        c = ServerClock()
        local = 1_794_199_386
        c.update(local + 10800, local)
        assert c.offset == 10800
        # 发生切换
        c.update(local + 7200, local)
        assert c.offset == 7200
        assert c.had_jump

    def test_smooths_small_noise(self):
        c = ServerClock()
        local = 1_794_199_386
        c.update(local + 7200, local)
        before = c.offset
        # 小抖动（1 秒）不应导致偏移变化超过 1 秒
        c.update(local + 7201, local + 1)
        assert abs(c.offset - before) <= 1.0

    def test_zero_offset_when_servers_match(self):
        c = ServerClock()
        local = 1_794_199_386
        c.update(local, local)
        assert c.offset == 0
