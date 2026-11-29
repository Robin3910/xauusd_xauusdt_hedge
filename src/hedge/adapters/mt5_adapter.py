"""MT5 适配器：连接管理、行情、下单、持仓查询。

要点：
- MetaTrader5 是同步阻塞 IPC，所有调用必须隔离在独立线程（见 engine）
- initialize 失败不抛异常，返回 False + last_error()，必须显式检查
- 下单结果需轮询确认（positions_get / history_deals_get），不能盲信 order_send 返回
- 一个终端 = 一个账号
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import MetaTrader5 as mt5

log = logging.getLogger(__name__)

# MT5 交易类型
ORDER_TYPE_BUY = mt5.ORDER_TYPE_BUY
ORDER_TYPE_SELL = mt5.ORDER_TYPE_SELL


@dataclass
class Mt5Tick:
    ts: int              # Unix 时间戳（UTC 语义，不受 broker K线偏移影响）
    bid: float
    ask: float
    spread: int          # points

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0


@dataclass
class Mt5Position:
    ticket: int
    symbol: str
    volume: float        # 手数（恒为正，方向看 type）
    price_open: float
    sl: float = 0.0
    tp: float = 0.0
    profit: float = 0.0
    comment: str = ""
    magic: int = 0
    # 0 = BUY, 1 = SELL。volume 恒为正，方向必须看这个字段。
    # 双 MT5 方案里同一腿既可能有多单也可能有空单，必须区分。
    type: int = 0

    @property
    def is_long(self) -> bool:
        return self.type == 0

    @property
    def is_short(self) -> bool:
        return self.type == 1


@dataclass
class Mt5Account:
    login: int
    server: str
    currency: str
    balance: float
    equity: float
    margin: float
    margin_free: float
    leverage: int


class ServerClock:
    """估算 broker 服务器时间与 UTC 的偏移。

    关键事实（实测）：
    - MT5 的 tick.time 与 K 线时间戳都是 **broker 服务器时间**，不是 UTC
    - 当前账号偏移 = +7200 秒（GMT+2）
    - 偏移会随夏令时切换（+3h <-> +2h），必须运行时动态估算，不能硬编码

    做法：offset = tick.time - time.time()，然后吸附到最近的 15 分钟
    （覆盖 GMT+5:30 / +5:45 这类非整小时偏移），并做平滑避免抖动。
    """

    def __init__(self, snap_seconds: int = 900):
        self.snap_seconds = snap_seconds
        self._offset: float | None = None
        self._last_jump: int = 0

    def update(self, server_ts: int, local_ts: float) -> float:
        raw = server_ts - local_ts
        # 吸附到最近 15 分钟
        snapped = round(raw / self.snap_seconds) * self.snap_seconds
        if self._offset is None:
            self._offset = snapped
        else:
            # 允许缓慢跟随，但检测到跳变（DST）立即切换
            if abs(snapped - self._offset) > 1800:
                self._offset = snapped
                self._last_jump = int(server_ts)
            else:
                self._offset = 0.9 * self._offset + 0.1 * snapped
        return self._offset

    @property
    def offset(self) -> float:
        return self._offset or 0.0

    @property
    def had_jump(self) -> bool:
        return self._last_jump > 0

    def to_utc(self, server_ts: int) -> int:
        """服务器时间戳 -> UTC 时间戳。"""
        return int(server_ts - self.offset)

    def from_utc(self, utc_ts: int) -> int:
        """UTC 时间戳 -> 服务器时间戳。"""
        return int(utc_ts + self.offset)


@dataclass
class Mt5Spec:
    """运行时读取的合约规格。"""
    symbol: str
    digits: int
    point: float
    trade_contract_size: float
    volume_min: float
    volume_max: float
    volume_step: float
    trade_tick_value: float
    trade_tick_size: float
    spread: int
    filling_mode: int
    swap_long: float
    swap_short: float
    swap_mode: int
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def oz_per_lot(self) -> float:
        return self.trade_contract_size

    @property
    def min_oz(self) -> float:
        """最小可交易盎司数。"""
        return self.volume_min * self.trade_contract_size


class Mt5Adapter:
    """MT5 适配器。线程安全：内部用锁保护初始化/重连。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.RLock()
        self._connected = False
        self._spec: Mt5Spec | None = None
        self._last_error: tuple[int, str] | None = None
        self._last_tick_ts: int = 0
        self.clock = ServerClock()

    # ---------------- 连接 ----------------

    def connect(self) -> bool:
        """连接终端。失败返回 False 并记录 last_error。"""
        with self._lock:
            kw: dict[str, Any] = {"path": self.cfg.terminal_path, "timeout": self.cfg.timeout_ms}
            if self.cfg.login:
                kw["login"] = self.cfg.login
            if self.cfg.password:
                kw["password"] = self.cfg.password
            if self.cfg.server:
                kw["server"] = self.cfg.server

            # 强制断掉可能残留的旧连接（IPC 死掉的连接 shutdown 不抛异常）
            try:
                mt5.shutdown()
            except Exception:  # pragma: no cover
                pass

            ok = mt5.initialize(**kw)
            if not ok:
                self._connected = False
                self._last_error = mt5.last_error()
                log.error("MT5 initialize 失败: %s", self._last_error)
                return False

            self._connected = True
            self._last_error = None
            ver = mt5.version()
            log.info("MT5 已连接 version=%s", ver)

            acct = mt5.account_info()
            if acct is None:
                log.error("MT5 已连接但拿不到账户信息: %s", mt5.last_error())
                self._connected = False
                return False
            log.info(
                "MT5 账户 login=%s server=%s balance=%.2f equity=%.2f leverage=%d",
                acct.login, acct.server, acct.balance, acct.equity, acct.leverage,
            )
            return True

    def ensure_connected(self) -> bool:
        with self._lock:
            if self._connected:
                # 探测连接活性：IPC 通道死后标志仍是 True，需主动发现并重连
                if mt5.terminal_info() is not None:
                    return True
                log.warning("MT5 连接探测失败（%s），自动重连", mt5.last_error())
                self._connected = False
            return self.connect()

    def disconnect(self) -> None:
        with self._lock:
            try:
                mt5.shutdown()
            except Exception:  # pragma: no cover
                pass
            self._connected = False
            log.info("MT5 已断开")

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> tuple[int, str] | None:
        return self._last_error

    # ---------------- 规格 ----------------

    def load_spec(self) -> Mt5Spec | None:
        """读取合约规格。symbol 名大小写敏感。"""
        with self._lock:
            if not self.ensure_connected():
                return None
            si = mt5.symbol_info(self.cfg.symbol)
            if si is None:
                log.error(
                    "symbol_info('%s') 返回 None。可能大小写不对或该品种未加载。",
                    self.cfg.symbol,
                )
                self._last_error = mt5.last_error()
                return None
            d = si._asdict()
            spec = Mt5Spec(
                symbol=d["name"],
                digits=d["digits"],
                point=d["point"],
                trade_contract_size=d["trade_contract_size"],
                volume_min=d["volume_min"],
                volume_max=d["volume_max"],
                volume_step=d["volume_step"],
                trade_tick_value=d["trade_tick_value"],
                trade_tick_size=d["trade_tick_size"],
                spread=d["spread"],
                filling_mode=d["filling_mode"],
                swap_long=d["swap_long"],
                swap_short=d["swap_short"],
                swap_mode=d["swap_mode"],
                raw=d,
            )
            self._spec = spec
            log.info(
                "MT5 规格 %s: 1手=%.0f盎司 min=%.2f手(%.1f盎司) step=%.2f spread=%d "
                "filling=%d swap_long=%.2f",
                spec.symbol, spec.trade_contract_size, spec.volume_min, spec.min_oz,
                spec.volume_step, spec.spread, spec.filling_mode, spec.swap_long,
            )
            return spec

    @property
    def spec(self) -> Mt5Spec | None:
        return self._spec

    def check_swap_expectation(self) -> tuple[bool, str]:
        """校验是否免息账号。返回 (是否匹配, 说明)。

        用户的实盘账号是免息账号，但开发/测试账号带隔夜费。
        这里不阻断交易，只做告警——避免因 broker 换算口径差异误阻断。
        """
        spec = self._spec
        if spec is None:
            return True, "规格未加载，跳过校验"
        expected = self.cfg.expect_swap_long
        actual = spec.swap_long
        if abs(actual - expected) <= self.cfg.swap_tolerance:
            return True, f"swap_long={actual:.4f}，符合预期（免息）"
        per_oz_night = actual * spec.point / spec.trade_contract_size
        per_oz_year = per_oz_night * 365
        return False, (
            f"swap_long={actual:.2f} 点（非预期 {expected}）"
            f" ≈ {per_oz_night:+.6f} USD/盎司/夜 ≈ {per_oz_year:+.3f} USD/盎司/年"
        )

    # ---------------- 行情 ----------------

    def tick(self) -> Mt5Tick | None:
        with self._lock:
            if not self.ensure_connected():
                return None
            t = mt5.symbol_info_tick(self.cfg.symbol)
            if t is None:
                self._last_error = mt5.last_error()
                log.warning("symbol_info_tick 失败: %s", self._last_error)
                return None
            # 仅在 tick 时间前进时才更新时钟偏移：休市/断流时旧 tick 反复返回，
            # 若每次都更新偏移会把陈旧行情补偿成“新鲜”，绕过 stale 冻结
            if int(t.time) != self._last_tick_ts:
                self.clock.update(int(t.time), time.time())
                self._last_tick_ts = int(t.time)
            # 注意：MT5 的 Tick 对象没有 spread 字段，点差由 bid/ask 推算
            spread_pts = 0
            if self._spec is not None and self._spec.point > 0:
                spread_pts = int(round((t.ask - t.bid) / self._spec.point))
            return Mt5Tick(
                ts=int(t.time), bid=float(t.bid), ask=float(t.ask), spread=spread_pts
            )

    def tick_utc(self) -> tuple[Mt5Tick | None, int | None]:
        """取 tick 并同时返回换算后的 UTC 时间戳。"""
        t = self.tick()
        if t is None:
            return None, None
        return t, self.clock.to_utc(t.ts)

    def account(self) -> Mt5Account | None:
        with self._lock:
            if not self.ensure_connected():
                return None
            a = mt5.account_info()
            if a is None:
                self._last_error = mt5.last_error()
                return None
            return Mt5Account(
                login=a.login, server=a.server, currency=a.currency,
                balance=a.balance, equity=a.equity, margin=a.margin,
                margin_free=a.margin_free, leverage=a.leverage,
            )

    # ---------------- 持仓 ----------------

    def positions(self, symbol: str | None = None, only_ours: bool = True) -> list[Mt5Position]:
        """持仓列表。only_ours=True 时只返回本策略的持仓（magic 过滤），
        避免用户手动仓位污染对账、成交确认与平仓逻辑。"""
        with self._lock:
            if not self.ensure_connected():
                return []
            sym = symbol or self.cfg.symbol
            arr = mt5.positions_get(symbol=sym)
            if arr is None:
                if mt5.last_error()[0] != 1:  # 1 = 无持仓（正常）
                    log.warning("positions_get 失败: %s", mt5.last_error())
                return []
            out = []
            for p in arr:
                d = p._asdict()
                magic = int(d.get("magic", 0))
                if only_ours and magic != self.cfg.magic:
                    continue
                out.append(
                    Mt5Position(
                        ticket=int(d["ticket"]), symbol=d["symbol"], volume=float(d["volume"]),
                        price_open=float(d["price_open"]), sl=float(d["sl"]), tp=float(d["tp"]),
                        profit=float(d["profit"]), comment=d.get("comment", ""),
                        magic=magic, type=int(d.get("type", 0)),
                    )
                )
            return out

    def net_volume(self, symbol: str | None = None) -> float:
        """净手数（多 - 空）。"""
        return sum(p.volume for p in self.positions(symbol))

    def deals_between(self, since_ts: int, until_ts: int) -> list[dict[str, Any]]:
        """拉取成交明细（用于手续费/隔夜息账本）。"""
        with self._lock:
            if not self.ensure_connected():
                return []
            arr = mt5.history_deals_get(since_ts, until_ts)
            if arr is None:
                return []
            return [d._asdict() for d in arr]

    # ---------------- 下单 ----------------

    def _filling_flags(self) -> int:
        """按 symbol 允许的 filling_mode 构造 type_filling。"""
        spec = self._spec
        fm = spec.filling_mode if spec else mt5.ORDER_FILLING_IOC
        if fm == 0:
            return mt5.ORDER_FILLING_FULL
        if fm == 1:
            return mt5.ORDER_FILLING_LIMIT
        if fm == 2:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_IOC

    def order_send(
        self,
        symbol: str,
        side: str,
        volume: float,
        price: float | None = None,
        sl: float = 0.0,
        tp: float = 0.0,
        comment: str = "hedge",
        deviation: int = 20,
    ) -> tuple[bool, str, int]:
        """下单。返回 (是否成功, 说明, retcode)。

        price=None 表示市价单（不推荐，见 config.execution.allow_market_order）。
        """
        with self._lock:
            if not self.ensure_connected():
                return False, "MT5 未连接", -1
            request: dict[str, Any] = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(volume),
                "type": ORDER_TYPE_BUY if side.lower() == "buy" else ORDER_TYPE_SELL,
                "magic": self.cfg.magic,
                "comment": comment,
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling_flags(),
            }
            request["price"] = 0.0 if price is None else float(price)
            if sl:
                request["sl"] = float(sl)
            if tp:
                request["tp"] = float(tp)
            request["deviation"] = deviation

            result = mt5.order_send(request)
            if result is None:
                err = mt5.last_error()
                log.error("order_send 返回 None: %s", err)
                return False, f"order_send None {err}", -1
            retcode = int(result.retcode)
            ok = retcode == mt5.TRADE_RETCODE_DONE
            log.info(
                "MT5 order_send %s %s %.2f手 @%s retcode=%d order=%s deal=%s %s",
                side, symbol, volume, request["price"], retcode,
                result.order, result.deal, result.comment,
            )
            if not ok:
                log.error("MT5 下单失败: %s", result.comment)
            return ok, str(result.comment), retcode

    def close_position(self, ticket: int, symbol: str | None = None) -> tuple[bool, str]:
        """按 ticket 平仓（反向单 + 市价）。"""
        with self._lock:
            if not self.ensure_connected():
                return False, "MT5 未连接"
            positions = mt5.positions_get(ticket=ticket)
            if not positions:
                return False, f"找不到持仓 ticket={ticket}"
            p = positions[0]._asdict()
            sym = symbol or p["symbol"]
            tick = mt5.symbol_info_tick(sym)
            if tick is None:
                return False, "拿不到 tick，无法计算平仓价"
            if p["type"] == ORDER_TYPE_BUY:
                price = float(tick.ask)
                order_type = ORDER_TYPE_SELL
            else:
                price = float(tick.bid)
                order_type = ORDER_TYPE_BUY
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": sym,
                "volume": float(p["volume"]),
                "type": order_type,
                "price": price,
                "deviation": 30,
                "magic": self.cfg.magic,
                "comment": "hedge_close",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling_flags(),
            }
            result = mt5.order_send(request)
            if result is None:
                return False, f"order_send None {mt5.last_error()}"
            ok = int(result.retcode) == mt5.TRADE_RETCODE_DONE
            return ok, str(result.comment)

    def wait_for_position(
        self, target_volume: float, symbol: str | None = None, timeout_s: float = 10.0
    ) -> tuple[bool, float]:
        """等待仓位达到目标手数（确认成交）。

        返回 (是否达到, 实际净手数)
        """
        deadline = time.time() + timeout_s
        net = self.net_volume(symbol)
        while time.time() < deadline:
            net = self.net_volume(symbol)
            if abs(net) >= abs(target_volume) - 1e-9:
                return True, net
            time.sleep(0.3)
        return False, net
