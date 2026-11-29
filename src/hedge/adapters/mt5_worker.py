"""MT5 worker 子进程：在一个独立进程内持有唯一��� MT5 终端连接。

为什么需要子进程：
    官方 MetaTrader5 Python 包是 **进程级单例** —— 一个 Python 进程只能连接一个
    MT5 终端，第二次 initialize() 会踢掉先前的连接（MQL5 官方论坛与
    StackOverflow 均确认）。因此「一台电脑上同时操作两个 MT5 终端」
    （GC 与 XAUUSD）必须把每个终端放进独立子进程。

通信协议（行分隔 JSON）：
    请求：{"id": 1, "op": "tick", "params": {...}}
    响应：{"id": 1, "ok": true, "result": {...}}
          {"id": 1, "ok": false, "error": "..."}

注意：stdout 只走协议，日志必须写 stderr，否则会污染协议流。

作为子进程入口运行：
    python -m hedge.adapters.mt5_worker
配置通过环境变量 HEDGE_MT5_WORKER_CFG（JSON）传入。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any

import MetaTrader5 as mt5

log = logging.getLogger("mt5_worker")


# --------------------------------------------------------------------------
# 单腿操作实现
# --------------------------------------------------------------------------

class Worker:
    """持有一个 MT5 终端连接，响应主进程命令。"""

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.symbol = str(cfg.get("symbol") or "").upper()
        self.magic = int(cfg.get("magic") or 0)
        self.connected = False
        self.last_error: tuple[int, str] | None = None
        self._last_tick_ts = 0

    # ---------------- 连接 ----------------

    def connect(self) -> dict[str, Any]:
        kw: dict[str, Any] = {"timeout": int(self.cfg.get("timeout_ms") or 60000)}
        path = self.cfg.get("terminal_path")
        if path:
            kw["path"] = str(path)
        if self.cfg.get("login"):
            kw["login"] = int(self.cfg["login"])
        if self.cfg.get("password"):
            kw["password"] = str(self.cfg["password"])
        if self.cfg.get("server"):
            kw["server"] = str(self.cfg["server"])

        # 强制断掉可能残留的旧连接（IPC 死掉的连接 shutdown 不抛异常）
        try:
            mt5.shutdown()
        except Exception:
            pass

        portable = bool(self.cfg.get("portable"))
        try:
            ok = mt5.initialize(portable=portable, **kw) if portable else mt5.initialize(**kw)
        except TypeError:
            # 老版本不支持 portable 关键字
            ok = mt5.initialize(**kw)

        if not ok:
            self.connected = False
            self.last_error = mt5.last_error()
            return {"ok": False, "error": f"initialize 失败: {self.last_error}"}

        self.connected = True
        self.last_error = None
        ver = mt5.version()
        acct = mt5.account_info()
        return {
            "ok": True,
            "version": ver,
            "account": self._account_dict(acct),
            "terminal_path": path or "",
        }

    def disconnect(self) -> dict[str, Any]:
        try:
            mt5.shutdown()
        except Exception:
            pass
        self.connected = False
        return {"ok": True}

    def ensure_connected(self) -> bool:
        if self.connected:
            if mt5.terminal_info() is not None:
                return True
            self.connected = False
        res = self.connect()
        return bool(res.get("ok"))

    # ---------------- 序列化辅助 ----------------

    @staticmethod
    def _account_dict(a: Any) -> dict[str, Any]:
        if a is None:
            return {}
        d = a._asdict()
        return {
            "login": int(d["login"]),
            "server": str(d["server"]),
            "currency": str(d["currency"]),
            "balance": float(d["balance"]),
            "equity": float(d["equity"]),
            "margin": float(d["margin"]),
            "margin_free": float(d["margin_free"]),
            "leverage": int(d["leverage"]),
        }

    @staticmethod
    def _position_dict(p: Any) -> dict[str, Any]:
        d = p._asdict()
        return {
            "ticket": int(d["ticket"]),
            "symbol": str(d["symbol"]),
            "type": int(d["type"]),
            "volume": float(d["volume"]),
            "price_open": float(d["price_open"]),
            "sl": float(d["sl"]),
            "tp": float(d["tp"]),
            "profit": float(d["profit"]),
            "comment": str(d.get("comment", "")),
            "magic": int(d.get("magic", 0)),
        }

    # ---------------- 操作分发 ----------------

    def op_connect(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.connect()

    def op_disconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.disconnect()

    def op_spec(self, params: dict[str, Any]) -> dict[str, Any]:
        """读取合约规格。symbol 名大小写敏感。"""
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        si = mt5.symbol_info(self.symbol)
        if si is None:
            self.last_error = mt5.last_error()
            return {"ok": False, "error": f"symbol_info('{self.symbol}') 返回 None"}
        d = si._asdict()
        return {
            "ok": True,
            "spec": {
                "symbol": d["name"],
                "digits": int(d["digits"]),
                "point": float(d["point"]),
                "trade_contract_size": float(d["trade_contract_size"]),
                "volume_min": float(d["volume_min"]),
                "volume_max": float(d["volume_max"]),
                "volume_step": float(d["volume_step"]),
                "trade_tick_value": float(d["trade_tick_value"]),
                "trade_tick_size": float(d["trade_tick_size"]),
                "spread": int(d["spread"]),
                "filling_mode": int(d["filling_mode"]),
                "swap_long": float(d["swap_long"]),
                "swap_short": float(d["swap_short"]),
                "swap_mode": int(d["swap_mode"]),
            },
        }

    def op_tick(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        t = mt5.symbol_info_tick(self.symbol)
        if t is None:
            self.last_error = mt5.last_error()
            return {"ok": False, "error": f"symbol_info_tick 失败: {self.last_error}"}
        return {
            "ok": True,
            "tick": {
                "ts": int(t.time),
                "bid": float(t.bid),
                "ask": float(t.ask),
                "last": float(t.last),
                "volume": int(t.volume),
            },
        }

    def op_account(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        a = mt5.account_info()
        if a is None:
            self.last_error = mt5.last_error()
            return {"ok": False, "error": f"account_info 失败: {self.last_error}"}
        return {"ok": True, "account": self._account_dict(a)}

    def op_positions(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        sym = params.get("symbol") or self.symbol
        only_ours = bool(params.get("only_ours", True))
        arr = mt5.positions_get(symbol=sym)
        if arr is None:
            # 1 = 无持仓（正常）
            if mt5.last_error()[0] != 1:
                return {"ok": False, "error": f"positions_get 失败: {mt5.last_error()}"}
            return {"ok": True, "positions": []}
        out = []
        for p in arr:
            magic = int(p._asdict().get("magic", 0))
            if only_ours and self.magic and magic != self.magic:
                continue
            out.append(self._position_dict(p))
        return {"ok": True, "positions": out}

    def op_orders(self, params: dict[str, Any]) -> dict[str, Any]:
        """挂单列表（重启后核对未确认订单用）。"""
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        sym = params.get("symbol") or self.symbol
        arr = mt5.orders_get(symbol=sym)
        if arr is None:
            return {"ok": True, "orders": []}
        out = []
        for o in arr:
            d = o._asdict()
            out.append({
                "ticket": int(d["ticket"]),
                "symbol": str(d["symbol"]),
                "type": int(d["type"]),
                "volume": float(d["volume"]),
                "volume_current": float(d.get("volume_current", 0)),
                "price_open": float(d["price_open"]),
                "state": int(d["state"]),
                "comment": str(d.get("comment", "")),
                "magic": int(d.get("magic", 0)),
            })
        return {"ok": True, "orders": out}

    def op_order_send(self, params: dict[str, Any]) -> dict[str, Any]:
        """下单。price=0 表示市价单。"""
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        sym = str(params.get("symbol") or self.symbol)
        side = str(params.get("side", "buy")).lower()
        volume = float(params["volume"])
        price = float(params.get("price") or 0.0)
        limit = bool(params.get("limit", False))

        if limit:
            order_type = mt5.ORDER_TYPE_BUY_LIMIT if side == "buy" else mt5.ORDER_TYPE_SELL_LIMIT
        else:
            order_type = mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL

        request: dict[str, Any] = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": sym,
            "volume": volume,
            "type": order_type,
            "magic": int(params.get("magic") or self.magic),
            "comment": str(params.get("comment") or "hedge"),
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": int(params.get("type_filling") or self._filling_flags()),
            "deviation": int(params.get("deviation") or 20),
        }
        request["price"] = price
        if params.get("sl"):
            request["sl"] = float(params["sl"])
        if params.get("tp"):
            request["tp"] = float(params["tp"])

        result = mt5.order_send(request)
        if result is None:
            err = mt5.last_error()
            return {"ok": False, "error": f"order_send None {err}", "retcode": -1}
        return {
            "ok": int(result.retcode) == mt5.TRADE_RETCODE_DONE,
            "retcode": int(result.retcode),
            "order": int(result.order),
            "deal": int(result.deal),
            "comment": str(result.comment),
            "price": float(result.price),
            "volume": float(result.volume),
        }

    def op_close_position(self, params: dict[str, Any]) -> dict[str, Any]:
        """按 ticket 平仓（反向单 + 市价）。"""
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        ticket = int(params["ticket"])
        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            return {"ok": False, "error": f"找不到持仓 ticket={ticket}"}
        p = positions[0]._asdict()
        sym = str(params.get("symbol") or p["symbol"])
        tick = mt5.symbol_info_tick(sym)
        if tick is None:
            return {"ok": False, "error": "拿不到 tick，无法计算平仓价"}
        if int(p["type"]) == mt5.ORDER_TYPE_BUY:
            price = float(tick.ask)
            order_type = mt5.ORDER_TYPE_SELL
        else:
            price = float(tick.bid)
            order_type = mt5.ORDER_TYPE_BUY
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": sym,
            "volume": float(p["volume"]),
            "type": order_type,
            "price": price,
            "deviation": int(params.get("deviation") or 30),
            "magic": int(params.get("magic") or self.magic),
            "comment": str(params.get("comment") or "hedge_close"),
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._filling_flags(),
        }
        result = mt5.order_send(request)
        if result is None:
            return {"ok": False, "error": f"order_send None {mt5.last_error()}"}
        return {
            "ok": int(result.retcode) == mt5.TRADE_RETCODE_DONE,
            "retcode": int(result.retcode),
            "order": int(result.order),
            "deal": int(result.deal),
            "comment": str(result.comment),
            "price": float(result.price),
        }

    def op_deals(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        since = int(params.get("since_ts", 0))
        until = int(params.get("until_ts", 0))
        arr = mt5.history_deals_get(since, until) if until else mt5.history_deals_get(since)
        if arr is None:
            return {"ok": True, "deals": []}
        return {"ok": True, "deals": [d._asdict() for d in arr]}

    def op_symbols(self, params: dict[str, Any]) -> dict[str, Any]:
        """列出全部品种（探测 GC 品种代码用）。"""
        if not self.ensure_connected():
            return {"ok": False, "error": f"MT5 未连接: {self.last_error}"}
        arr = mt5.symbols_get()
        if arr is None:
            return {"ok": True, "symbols": []}
        out = []
        for s in arr:
            d = s._asdict()
            out.append({
                "name": str(d["name"]),
                "description": str(d.get("description", "")),
                "path": str(d.get("path", "")),
                "digits": int(d["digits"]),
                "trade_contract_size": float(d.get("trade_contract_size", 0)),
                "volume_min": float(d.get("volume_min", 0)),
                "volume_step": float(d.get("volume_step", 0)),
                "spread": int(d.get("spread", 0)),
                "visible": bool(d.get("visible", True)),
            })
        return {"ok": True, "symbols": out}

    def _filling_flags(self) -> int:
        """按 symbol 允许的 filling_mode 构造 type_filling。"""
        si = mt5.symbol_info(self.symbol)
        fm = int(si.filling_mode) if si is not None else mt5.ORDER_FILLING_IOC
        if fm == 0:
            return mt5.ORDER_FILLING_FULL
        if fm == 1:
            return mt5.ORDER_FILLING_LIMIT
        if fm == 2:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_IOC

    # ---------------- 路由 ----------------

    OPS = {
        "connect": "op_connect",
        "disconnect": "op_disconnect",
        "spec": "op_spec",
        "tick": "op_tick",
        "account": "op_account",
        "positions": "op_positions",
        "orders": "op_orders",
        "order_send": "op_order_send",
        "close_position": "op_close_position",
        "deals": "op_deals",
        "symbols": "op_symbols",
    }

    def dispatch(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
        fn_name = self.OPS.get(op)
        if fn_name is None:
            return {"ok": False, "error": f"未知操作: {op}"}
        try:
            return getattr(self, fn_name)(params or {})
        except Exception as e:  # 单个命令失败不能拖垮整个 worker
            log.exception("操作 %s 异常", op)
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# --------------------------------------------------------------------------
# 进程入口
# --------------------------------------------------------------------------

def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [mt5-worker] %(message)s",
        stream=sys.stderr,
        force=True,
    )

    raw = os.environ.get("HEDGE_MT5_WORKER_CFG", "{}")
    try:
        cfg = json.loads(raw)
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"配置解析失败: {e}"}), flush=True)
        return 2

    worker = Worker(cfg)
    log.info("worker 启动：symbol=%s path=%s", worker.symbol, cfg.get("terminal_path", ""))

    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = 0
        try:
            req = json.loads(line)
            req_id = int(req.get("id", 0))
            op = str(req.get("op", ""))
            params = req.get("params") or {}
            result = worker.dispatch(op, params)
        except Exception as e:  # 协议层错误也要回包
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        result["id"] = req_id
        out.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
        out.flush()

        if req_id and op == "disconnect":
            break

    log.info("worker 退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
