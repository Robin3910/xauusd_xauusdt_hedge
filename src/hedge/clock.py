"""统一 UTC 时钟 + 资金费率结算节点计算。

要点：
- 系统内所有时间都是带时区的 UTC datetime / Unix 时间戳
- 结算节点不硬编码，从 Gate 合约信息读取 funding_next_apply / funding_interval / funding_offset
- 守卫：平仓/建仓不能落在节点前后 buffer 内
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_ts() -> int:
    return int(now_utc().timestamp())


def to_ts(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError("datetime 必须带时区")
    return int(dt.timestamp())


def from_ts(ts: int | float) -> datetime:
    return datetime.fromtimestamp(float(ts), tz=UTC)


@dataclass
class FundingSchedule:
    """资金费率结算节点序列。

    interval_seconds: 结算间隔（默认 14400 = 4h）
    offset_seconds:   节点相对整点的偏移（Gate funding_offset，通常 0）
    next_apply_ts:   下一次结算时间戳
    """

    interval_seconds: int = 14400
    offset_seconds: int = 0
    next_apply_ts: int = 0

    def copy_with(
        self,
        interval_seconds: int | None = None,
        offset_seconds: int | None = None,
        next_apply_ts: int | None = None,
    ) -> "FundingSchedule":
        """返回新实例（dataclass 是 frozen，不能就地改）。"""
        return FundingSchedule(
            interval_seconds=(
                self.interval_seconds if interval_seconds is None else interval_seconds
            ),
            offset_seconds=(
                self.offset_seconds if offset_seconds is None else offset_seconds
            ),
            next_apply_ts=(
                self.next_apply_ts if next_apply_ts is None else next_apply_ts
            ),
        )

    @property
    def interval_hours(self) -> int:
        return self.interval_seconds // 3600

    def nodes(self, count: int = 24, now: int | None = None) -> list[int]:
        """返回结算节点时间戳（升序）。

        包含 now 之前 count-1 个节点，以及 now 之后最近的一个节点
        （必须包含未来节点，否则 near_node 会漏掉即将到来的结算）。
        """
        base = now if now is not None else now_ts()
        if self.next_apply_ts <= 0:
            # 没有 next_apply 时，按 interval 对齐推算
            anchor = int(base // self.interval_seconds * self.interval_seconds)
            anchor += self.offset_seconds
        else:
            anchor = self.next_apply_ts
        # 回退到 <= base 的最后一个节点
        t = anchor
        while t > base:
            t -= self.interval_seconds
        out: list[int] = []
        for _ in range(count):
            out.append(t)
            t += self.interval_seconds
        # 保证包含 base 之后最近的一个节点
        if out and out[-1] <= base:
            out.append(out[-1] + self.interval_seconds)
        return out

    def seconds_to_next(self, now: int | None = None) -> float:
        base = now if now is not None else now_ts()
        if self.next_apply_ts <= 0:
            anchor = int(base // self.interval_seconds * self.interval_seconds)
            anchor += self.offset_seconds
        else:
            anchor = self.next_apply_ts
        while anchor <= base:
            anchor += self.interval_seconds
        return float(anchor - base)

    def near_node(
        self, ts: int | None = None, buffer_s: int = 120
    ) -> tuple[bool, int | None, float]:
        """判断某时刻是否落在结算节点附近。

        返回 (是否危险, 最近的节点时间戳, 距该节点秒数)
        危险区间：节点前 buffer_s 到节点后 buffer_s
        另外节点后 post_settlement_delay 内也算危险（结算竞态）
        """
        base = ts if ts is not None else now_ts()
        best_node = None
        best_dist = float("inf")
        for node in self.nodes(count=48, now=base):
            d = base - node
            if abs(d) < abs(best_dist):
                best_dist = float(d)
                best_node = node
        if best_node is None:
            return False, None, float("inf")
        # d > 0: 已经过节点 d 秒；d < 0: 距节点还有 -d 秒
        if -buffer_s <= best_dist <= buffer_s:
            return True, best_node, best_dist
        return False, best_node, best_dist

    def last_settled(self, now: int | None = None) -> int | None:
        """最近一个已经过去的结算节点时间戳。"""
        base = now if now is not None else now_ts()
        nodes = self.nodes(count=48, now=base)
        past = [n for n in nodes if n <= base]
        return past[-1] if past else None


class FundingGuard:
    """资金费率节点守卫。"""

    def __init__(self, schedule: FundingSchedule, buffer_s: int = 120, post_delay_s: int = 30):
        self.schedule = schedule
        self.buffer_s = buffer_s
        self.post_delay_s = post_delay_s

    def is_blocked(self, ts: int | None = None) -> bool:
        """是否禁止下单（平仓/建仓通用）。"""
        base = ts if ts is not None else now_ts()
        dangerous, node, dist = self.schedule.near_node(base, self.buffer_s)
        if dangerous:
            return True
        # 节点刚过，结算竞态窗口
        if dist > 0 and dist <= self.post_delay_s:
            return True
        return False

    def next_safe_ts(self, ts: int | None = None) -> int:
        """下一个安全时刻。"""
        base = ts if ts is not None else now_ts()
        for cand in range(base, base + self.schedule.interval_seconds * 2, 5):
            if not self.is_blocked(cand):
                return cand
        return base + self.schedule.interval_seconds

    def describe(self, ts: int | None = None) -> str:
        base = ts if ts is not None else now_ts()
        dangerous, node, dist = self.schedule.near_node(base, self.buffer_s)
        if dangerous:
            sign = "后" if dist > 0 else "前"
            return f"距结算节点 {abs(dist):.0f}s {sign}（节点 {from_ts(node):%Y-%m-%d %H:%M} UTC）"
        return f"距下次结算 {self.schedule.seconds_to_next(base):.0f}s"


def hhmm_to_dt(hhmm: str, base: datetime | None = None) -> datetime:
    """'09:00' -> 当天/次日的 UTC datetime。"""
    h, m = (int(x) for x in hhmm.split(":"))
    base = base or now_utc()
    d = base.replace(hour=h, minute=m, second=0, microsecond=0)
    if d <= base:
        d += timedelta(days=1)
    return d
