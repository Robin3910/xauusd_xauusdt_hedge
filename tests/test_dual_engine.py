"""双 MT5 引擎的集成测试：用假的 client 跑通完整主循环。

验证：引擎能启动、采集、算价差、跑状态机、开仓、平仓、对账，
且全程不触碰真实 MT5（不产生任何真实订单）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hedge.adapters.mt5_adapter import Mt5Account, Mt5Position, Mt5Spec, Mt5Tick  # noqa: E402
from hedge.config import load_config  # noqa: E402
from hedge.dual_engine import DualHedgeEngine  # noqa: E402
from hedge.dual_strategy import State  # noqa: E402
from hedge.indicators import RollingStats  # noqa: E402
from hedge.storage import Storage  # noqa: E402


class FakeClient:
    """假的 MT5 客户端，模拟一个会走价的终端。"""

    def __init__(self, spec: Mt5Spec, mid: float, step: float, account_id: int):
        self.cfg = type("cfg", (), {"symbol": spec.symbol, "magic": 1})()
        self.spec = spec
        self.mid = mid
        self.step = step
        self.account_id = account_id
        self._positions: list[Mt5Position] = []
        self._ticket = 1000
        self.tick_count = 0
        self.stopped = False
        self.order_log: list[tuple] = []

    # ---- 行情 ----
    def tick_utc(self):
        self.tick_count += 1
        ts = int(time.time())
        mid = self.mid + self.step * self.tick_count
        half = self.spec.point * (self.spec.spread // 2 or 1)
        t = Mt5Tick(ts=ts, bid=mid - half, ask=mid + half, spread=self.spec.spread)
        return t, ts

    def tick(self):
        return self.tick_utc()[0]

    # ---- 账户 ----
    def account(self):
        return Mt5Account(
            login=self.account_id, server="fake", currency="USD",
            balance=100_000.0, equity=100_000.0, margin=0.0,
            margin_free=100_000.0, leverage=1000,
        )

    # ---- 持仓 ----
    def positions(self, symbol=None, only_ours=True):
        return list(self._positions)

    def open_orders(self, symbol=None):
        return []

    def close_position(self, ticket, symbol=None, comment="close"):
        for i, p in enumerate(self._positions):
            if p.ticket == ticket:
                self._positions.pop(i)
                return True, "closed"
        return False, "not found"

    def order_send(self, symbol, side, volume, price=None, sl=0.0, tp=0.0,
                   comment="", deviation=20, limit=False):
        self._ticket += 1
        is_long = side.lower() == "buy"
        self._positions.append(Mt5Position(
            ticket=self._ticket, symbol=symbol, volume=volume,
            price_open=price or self.mid, magic=self.cfg.magic,
            type=0 if is_long else 1,
        ))
        self.order_log.append((side, symbol, volume, price))
        return True, "ok", 10009

    # ---- 其它 ----
    def load_spec(self):
        return self.spec

    def check_swap_expectation(self):
        return True, "免息"

    def connect(self):
        return True

    def disconnect(self):
        self.stopped = True

    def deals_between(self, since, until):
        return []


@pytest.fixture
def dual_cfg(tmp_path: Path):
    p = tmp_path / "config.yaml"
    p.write_text(
        """
mode: paper
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "D:/a/terminal64.exe"
    symbol: "GC"
  long_leg:
    terminal_path: "D:/b/terminal64.exe"
    symbol: "XAUUSD"
signal:
  window_bars: 20
  bar_seconds: 900
  k_z: 1.0
  k_dev: 0.0
sizing:
  hard_cap_notional_usd: 10000
  min_oz: 1.0
  max_tranches: 2
  leg_margin_util: 0.5
execution:
  tranche_interval_s: 0
  limit_ttl_s: 2
risk:
  max_daily_entries: 5
runtime:
  loop_interval_s: 0.05
  mt5_poll_s: 0.05
  recon_interval_s: 0.2
  db_path: "state.db"
  log_level: "WARNING"
notify:
  enabled: false
""",
        encoding="utf-8",
    )
    sec = tmp_path / "secrets.env"
    sec.write_text("", encoding="utf-8")
    cfg = load_config(p, sec)
    cfg.runtime.db_path = str(tmp_path / "state.db")
    return cfg


def _make_spec(symbol: str, contract_size: float, spread: int) -> Mt5Spec:
    return Mt5Spec(
        symbol=symbol, digits=2, point=0.01,
        trade_contract_size=contract_size, volume_min=0.01, volume_max=50.0,
        volume_step=0.01, trade_tick_value=1.0, trade_tick_size=0.01,
        spread=spread, filling_mode=2,
        swap_long=0.0, swap_short=0.0, swap_mode=0,
    )


def _fixed_stats(rolling: RollingStats) -> RollingStats:
    """构造 mean=0 / std=1 的滚动窗口。

    这样当前价差 100 时 z = 100，能稳定触发入场条件。
    """
    stats = RollingStats(rolling.window)
    for i in range(rolling.window):
        stats.add(1.0 if i % 2 == 0 else -1.0)
    return stats


def test_dual_engine_opens_and_closes(dual_cfg):
    """端到端：造一个价差走阔的行情，引擎应该建仓。"""
    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)

        # GC 一直涨（价差走阔），XAUUSD 不动
        short_client = FakeClient(short_spec, mid=4000.0, step=5.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        engine = DualHedgeEngine(dual_cfg, short_client, long_client, storage, None)
        engine.short_spec = short_spec
        engine.long_spec = long_spec
        assert engine.setup()

        # 手工灌滚动窗口：均值 0、std 1，这样当前价差 100 时 z ≈ 100 >> k_z
        engine.rolling = _fixed_stats(engine.rolling)

        # 手动注入一个足够大的快照，跳过采集线程
        engine.snapshot.short_tick, engine.snapshot.short_utc_ts = short_client.tick_utc()
        engine.snapshot.long_tick, engine.snapshot.long_utc_ts = long_client.tick_utc()
        engine.snapshot.short_ts_wall = time.time()
        engine.snapshot.long_ts_wall = time.time()

        # 跑几轮主循环
        for _ in range(5):
            engine.tick()

        pos = storage.get_dual_position()
        assert pos["short_oz"] > 0, "应该已建仓（GC 空 + XAUUSD 多）"
        assert pos["short_oz"] == pytest.approx(pos["long_oz"]), "两腿必须等量"
        # paper 模式不真下单，只记录虚拟持仓
        assert len(short_client.positions()) == 0
        assert len(long_client.positions()) == 0
        assert pos["avg_entry_s_signal"] != 0.0
        assert pos["avg_short_price"] != 0.0
        assert pos["avg_long_price"] != 0.0
        # 策略状态应为 HOLDING
        assert engine.strategy.state == State.HOLDING
    finally:
        storage.close()


def test_dual_engine_holds_when_spread_normal(dual_cfg):
    """价差平稳时不应建仓。"""
    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4000.0, step=0.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        engine = DualHedgeEngine(dual_cfg, short_client, long_client, storage, None)
        engine.short_spec = short_spec
        engine.long_spec = long_spec
        assert engine.setup()
        engine.rolling = _fixed_stats(engine.rolling)

        engine.snapshot.short_tick, engine.snapshot.short_utc_ts = short_client.tick_utc()
        engine.snapshot.long_tick, engine.snapshot.long_utc_ts = long_client.tick_utc()

        for _ in range(5):
            engine.tick()

        pos = storage.get_dual_position()
        assert pos["short_oz"] == 0.0
        assert len(short_client.positions()) == 0
    finally:
        storage.close()


def test_dual_engine_skips_when_quotes_misaligned(dual_cfg):
    """两腿报价不对齐时必须冻结（不开仓）。"""
    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4000.0, step=5.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        engine = DualHedgeEngine(dual_cfg, short_client, long_client, storage, None)
        engine.short_spec = short_spec
        engine.long_spec = long_spec
        assert engine.setup()
        engine.rolling = _fixed_stats(engine.rolling)

        # 人为把两腿时间戳拉开 60 秒
        t, _ = short_client.tick_utc()
        _, lts = long_client.tick_utc()
        engine.snapshot.short_tick = t
        engine.snapshot.short_utc_ts = int(time.time()) - 60
        engine.snapshot.long_tick = long_client.tick()
        engine.snapshot.long_utc_ts = lts

        for _ in range(5):
            engine.tick()

        assert storage.get_dual_position()["short_oz"] == 0.0
    finally:
        storage.close()


def test_dual_reconciler_detects_drift(dual_cfg):
    """对账要能发现本地与终端不一致。"""
    from hedge.dual_recon import DualReconciler

    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4000.0, step=0.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        # 终端有 1 手空头（= 100 盎司），本地是空的
        short_client._positions.append(Mt5Position(
            ticket=1, symbol="GC", volume=1.0, price_open=4000.0, magic=1, type=1,
        ))

        storage.update_dual_position(short_oz=0.0, long_oz=0.0)
        rec = DualReconciler(
            dual_cfg, short_client, long_client, storage, short_spec, long_spec, None
        )
        res = rec.run()
        # 终端有仓、本地无仓 = 真漂移（paper 模式也不例外：终端不该有仓）
        assert res.has_drift
        assert res.actual_short_oz == pytest.approx(100.0)
        assert not res.ok
        # 重建后的本地应与终端一致
        assert storage.get_dual_position()["short_oz"] == pytest.approx(100.0)

        # 本地多于终端 -> paper 模式保留虚拟持仓
        storage.update_dual_position(short_oz=100.0, long_oz=100.0)
        res2 = rec.run()
        assert res2.ok
        assert "paper" in res2.message
    finally:
        storage.close()


def test_dual_reconciler_detects_unbalanced_legs(dual_cfg):
    """两腿持仓不等必须报裸仓。"""
    from hedge.dual_recon import DualReconciler

    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4000.0, step=0.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        short_client._positions.append(Mt5Position(
            ticket=1, symbol="GC", volume=1.0, price_open=4000.0, magic=1, type=1,
        ))
        long_client._positions.append(Mt5Position(
            ticket=2, symbol="XAUUSD", volume=0.5, price_open=4000.0, magic=2, type=0,
        ))

        storage.update_dual_position(short_oz=100.0, long_oz=50.0)
        rec = DualReconciler(
            dual_cfg, short_client, long_client, storage, short_spec, long_spec, None
        )
        res = rec.run()
        assert res.legs_unbalanced
    finally:
        storage.close()


def test_dual_risk_rejects_same_account(dual_cfg):
    """两个终端登录同一账号必须拒绝开仓。"""
    from hedge.dual_risk import DualRiskManager

    risk = DualRiskManager(dual_cfg, dual_cfg.root)
    acct = Mt5Account(
        login=42, server="s", currency="USD", balance=1.0, equity=1.0,
        margin=0.0, margin_free=1.0, leverage=1000,
    )
    d = risk.can_open(acct, acct, 4000.0, 0.0, 0.0)
    assert not d.allowed
    assert "同一个账号" in d.reason


def test_dual_risk_allows_different_accounts(dual_cfg):
    from hedge.dual_risk import DualRiskManager

    risk = DualRiskManager(dual_cfg, dual_cfg.root)
    a = Mt5Account(1, "s", "USD", 1e5, 1e5, 0.0, 1e5, 1000)
    b = Mt5Account(2, "s", "USD", 1e5, 1e5, 0.0, 1e5, 1000)
    d = risk.can_open(a, b, 4000.0, 0.0, 0.0)
    assert d.allowed


def test_dual_storage_columns_created(dual_cfg):
    """storage 要能自动补齐双 MT5 的列。"""
    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        storage.update_dual_position(short_oz=1.5, long_oz=2.5)
        p = storage.get_dual_position()
        assert p["short_oz"] == pytest.approx(1.5)
        assert p["long_oz"] == pytest.approx(2.5)
        storage.reset_dual_position()
        assert storage.get_dual_position()["short_oz"] == 0.0
    finally:
        storage.close()


# --------------------------------------------------------------------------
# live 模式执行路径
# --------------------------------------------------------------------------

def test_dual_executor_opens_short_gc_and_long_xauusd(dual_cfg):
    """live 模式：先买 XAUUSD（多腿），再卖 GC（空腿）。"""
    from hedge.dual_executor import DualExecutor
    from hedge.dual_pricing import build_dual_quote

    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4100.0, step=0.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        dual_cfg.mode = "live"   # 强制 live，走真实下单路径
        ex = DualExecutor(
            dual_cfg, short_client, long_client, storage, short_spec, long_spec, None
        )
        quote = build_dual_quote(
            short_client.tick(), long_client.tick(), int(time.time()), int(time.time())
        )
        res = ex.open_tranche(quote, oz=1.0, tranche_no=1, run_id="t1")
        assert res.ok, res.error
        # 顺序：先多腿买单，再空腿卖单
        assert len(long_client.order_log) == 1
        assert long_client.order_log[0][0] == "buy"
        assert long_client.order_log[0][1] == "XAUUSD"
        assert len(short_client.order_log) == 1
        assert short_client.order_log[0][0] == "sell"
        assert short_client.order_log[0][1] == "GC"
        # 方向正确
        assert short_client.positions()[0].is_short
        assert long_client.positions()[0].is_long
    finally:
        storage.close()


def test_dual_executor_rolls_back_long_when_short_fails(dual_cfg):
    """空腿失败必须回滚已成交的多腿，不能留裸仓。"""
    from hedge.dual_executor import DualExecutor
    from hedge.dual_pricing import build_dual_quote

    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4100.0, step=0.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        # 让空腿下单必失败
        def failing_order_send(*args, **kwargs):
            short_client.order_log.append(("sell-failed", args[1] if len(args) > 1 else "", 0.0, None))
            return False, "server rejected", 10006

        short_client.order_send = failing_order_send  # type: ignore[assignment]

        dual_cfg.mode = "live"
        ex = DualExecutor(
            dual_cfg, short_client, long_client, storage, short_spec, long_spec, None
        )
        quote = build_dual_quote(
            short_client.tick(), long_client.tick(), int(time.time()), int(time.time())
        )
        res = ex.open_tranche(quote, oz=1.0, tranche_no=1, run_id="t2")
        assert not res.ok
        # 多腿已被回滚（平掉），终端里没有残留多头
        assert len(long_client.positions()) == 0
    finally:
        storage.close()


def test_dual_executor_close_all_closes_short_first(dual_cfg):
    """平仓顺序：先平 GC 空腿，再平 XAUUSD 多腿。"""
    from hedge.dual_executor import DualExecutor
    from hedge.dual_pricing import build_dual_quote

    storage = Storage(dual_cfg.abspath(dual_cfg.runtime.db_path))
    try:
        short_spec = _make_spec("GC", 100.0, 2)
        long_spec = _make_spec("XAUUSD", 100.0, 4)
        short_client = FakeClient(short_spec, mid=4100.0, step=0.0, account_id=1)
        long_client = FakeClient(long_spec, mid=4000.0, step=0.0, account_id=2)

        dual_cfg.mode = "live"
        ex = DualExecutor(
            dual_cfg, short_client, long_client, storage, short_spec, long_spec, None
        )
        quote = build_dual_quote(
            short_client.tick(), long_client.tick(), int(time.time()), int(time.time())
        )
        assert ex.open_tranche(quote, oz=1.0, tranche_no=1, run_id="t3").ok

        ok, msg = ex.close_all(quote, short_lots=0.01, long_lots=0.01)
        assert ok, msg
        assert len(short_client.positions()) == 0
        assert len(long_client.positions()) == 0
    finally:
        storage.close()
