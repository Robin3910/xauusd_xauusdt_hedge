"""滚动指标：MA / STD / z-score。

设计：
- 用 deque 维护固定窗口的样本，O(1) 更新
- 样本不足时 signal_ready = False（不交易）
- 基差水平会漂移（实测 8月 +1.28 → 11月 +7.59），滚动 MA 自动跟随
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass


@dataclass
class IndicatorState:
    ready: bool
    ma: float
    std: float
    z: float
    dev: float
    n: int

    @property
    def usable(self) -> bool:
        return self.ready and self.std > 1e-9


class RollingStats:
    """滚动均值/标准差/z-score。"""

    def __init__(self, window: int):
        if window < 2:
            raise ValueError("window 至少为 2")
        self.window = window
        self._buf: deque[float] = deque(maxlen=window)
        self._sum = 0.0
        self._sum_sq = 0.0

    def __len__(self) -> int:
        return len(self._buf)

    @property
    def count(self) -> int:
        return len(self._buf)

    @property
    def full(self) -> bool:
        return len(self._buf) >= self.window

    def add(self, value: float) -> None:
        if len(self._buf) == self.window:
            old = self._buf[0]
            self._sum -= old
            self._sum_sq -= old * old
        self._buf.append(value)
        self._sum += value
        self._sum_sq += value * value

    @property
    def mean(self) -> float:
        return self._sum / len(self._buf) if self._buf else 0.0

    @property
    def std(self) -> float:
        """总体标准差。"""
        n = len(self._buf)
        if n < 2:
            return 0.0
        var = self._sum_sq / n - (self._sum / n) ** 2
        return math.sqrt(max(var, 0.0))

    def state(self, current: float | None = None) -> IndicatorState:
        n = len(self._buf)
        if n < 2:
            return IndicatorState(False, 0.0, 0.0, 0.0, 0.0, n)
        ma = self.mean
        sd = self.std
        if current is None:
            return IndicatorState(self.full, ma, sd, 0.0, 0.0, n)
        dev = current - ma
        z = dev / sd if sd > 1e-9 else 0.0
        return IndicatorState(self.full, ma, sd, z, dev, n)

    def values(self) -> list[float]:
        return list(self._buf)


class BarAggregator:
    """把 tick 级价差聚合为固定长度 bar（默认 15 分钟）。

    用于 MA 偏离检测。样本不足时不交易。
    """

    def __init__(self, bar_seconds: int = 900):
        self.bar_seconds = bar_seconds
        self._current: dict[str, float] = {}  # name -> value
        self._bar_ts: int = 0
        self.completed: list[tuple[int, float]] = []
        self._pending: dict[str, tuple[int, float]] = {}

    def _bar_start(self, ts: int) -> int:
        return ts - (ts % self.bar_seconds)

    def add(self, name: str, ts: int, value: float) -> None:
        start = self._bar_start(ts)
        if self._bar_ts and start != self._bar_ts:
            self._flush()
        self._bar_ts = start
        self._pending[name] = (start, value)

    def _flush(self) -> None:
        if not self._pending or not self._bar_ts:
            self._pending.clear()
            return
        # 同一 bar 内取最后一个有效值（用主指标）
        vals = list(self._pending.values())
        self.completed.append((self._bar_ts, vals[-1][1]))
        self._pending.clear()

    def tick(self) -> None:
        """由主循环周期调用，检查是否跨越 bar 边界。"""
        if not self._pending:
            return
        start = self._bar_start(max(v[0] for v in self._pending.values()))
        if start != self._bar_ts:
            self._flush()
            self._bar_ts = start

    @property
    def count(self) -> int:
        return len(self.completed)

    def last(self) -> tuple[int, float] | None:
        return self.completed[-1] if self.completed else None
