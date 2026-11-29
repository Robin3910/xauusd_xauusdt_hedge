"""MT5 远程客户端：主进程通过子进程 worker 操作 MT5 终端。

配套 mt5_worker.py。每个 leg 一个 worker 子进程，各持一个独立 MT5 连接。
主进程侧的接口与本地 Mt5Adapter 保持一致，便于复用策略/风控/对账层。

线程安全：所有命令走同一把锁（stdin 写入 + stdout 读取必须成对，
否则并发下响应会串包）。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .mt5_adapter import Mt5Account, Mt5Position, Mt5Spec, Mt5Tick, ServerClock

log = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class RemoteTick:
    ts: int
    bid: float
    ask: float
    last: float = 0.0
    volume: int = 0


class Mt5WorkerError(RuntimeError):
    pass


class RemoteMt5Client:
    """主进程侧的 MT5 客户端（对应一个 worker 子进程）。"""

    def __init__(self, cfg, name: str = "leg"):
        self.cfg = cfg
        self.name = name
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self._req_id = 0
        self._spec: Mt5Spec | None = None
        self._connected = False
        self._last_error: tuple[int, str] | None = None
        # broker 服务器时间 -> UTC 的偏移估算（每个终端独立）
        self.clock = ServerClock()
        self._last_tick_ts = 0

    # ---------------- 进程生命周期 ----------------

    def _worker_cfg(self) -> dict[str, Any]:
        return {
            "terminal_path": self.cfg.terminal_path,
            "symbol": self.cfg.symbol,
            "login": self.cfg.login,
            "password": self.cfg.password,
            "server": self.cfg.server,
            "timeout_ms": self.cfg.timeout_ms,
            "magic": self.cfg.magic,
            "portable": bool(getattr(self.cfg, "portable", False)),
        }

    def start(self) -> bool:
        """拉起 worker 子进程并完成连接。"""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            env = dict(os.environ)
            env["HEDGE_MT5_WORKER_CFG"] = json.dumps(self._worker_cfg(), ensure_ascii=False)
            env["PYTHONIOENCODING"] = "utf-8"
            cmd = [sys.executable, "-m", "hedge.adapters.mt5_worker"]
            log.info("[%s] 启动 MT5 worker: %s", self.name, " ".join(cmd))
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=None,          # worker 日志直接继承到主进程 stderr
                    env=env,
                    cwd=str(_ROOT),
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except Exception as e:
                log.error("[%s] worker 启动失败: %s", self.name, e)
                return False

            res = self._call("connect", {}, timeout=90.0)
            if not res.get("ok"):
                log.error("[%s] worker 连接失败: %s", self.name, res.get("error"))
                # 连接失败必须回收子进程，否则会留下孤儿进程
                self._kill_proc()
                self._connected = False
                return False
            self._connected = True
            acct = res.get("account") or {}
            log.info(
                "[%s] MT5 已连接 login=%s server=%s balance=%.2f equity=%.2f lev=%d",
                self.name, acct.get("login"), acct.get("server"),
                acct.get("balance", 0.0), acct.get("equity", 0.0), acct.get("leverage", 0),
            )
            return True

    def stop(self) -> None:
        with self._lock:
            if self._proc is None:
                return
            try:
                self._call("disconnect", {}, timeout=5.0)
            except Exception:
                pass
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=5)
            except Exception:
                self._kill_proc()
            self._proc = None
            self._connected = False
            log.info("[%s] worker 已停止", self.name)

    def _kill_proc(self) -> None:
        """强制回收 worker 子进程。"""
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # ---------------- 命令调用 ----------------

    def _call(self, op: str, params: dict[str, Any] | None = None,
              timeout: float = 30.0) -> dict[str, Any]:
        """发送命令并等待响应。必须在 self._lock 内调用。"""
        if self._proc is None or self._proc.poll() is not None:
            raise Mt5WorkerError(f"[{self.name}] worker 进程未运行")
        assert self._proc.stdin is not None and self._proc.stdout is not None

        self._req_id += 1
        req = {"id": self._req_id, "op": op, "params": params or {}}
        try:
            self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except Exception as e:
            raise Mt5WorkerError(f"[{self.name}] worker 写入失败: {e}") from e

        # 逐行读直到拿到匹配 id 的响应（worker 保证一请求一响应，无并发）
        deadline = time.time() + timeout
        while True:
            if time.time() > deadline:
                raise Mt5WorkerError(f"[{self.name}] worker 调用超时 ({op})")
            line = self._proc.stdout.readline()
            if not line:
                raise Mt5WorkerError(f"[{self.name}] worker 进程已退出")
            line = line.strip()
            if not line:
                continue
            try:
                resp = json.loads(line)
            except ValueError:
                # 忽略非协议行（理论上不该出现）
                log.warning("[%s] 忽略非协议输出: %s", self.name, line[:200])
                continue
            if int(resp.get("id", 0)) == self._req_id:
                return resp

    def call(self, op: str, params: dict[str, Any] | None = None,
             timeout: float = 30.0) -> dict[str, Any]:
        with self._lock:
            try:
                return self._call(op, params, timeout)
            except Mt5WorkerError:
                # worker 挂了 -> 拉起来重连一次
                log.warning("[%s] worker 调用失败，尝试重启", self.name)
                if not self._restart():
                    raise
                return self._call(op, params, timeout)

    def _restart(self) -> bool:
        """重启 worker。返回是否恢复。"""
        self._kill_proc()
        self._proc = None
        self._connected = False
        # start() 内部会调用 connect
        return self.start()

    # ---------------- 高层接口（与 Mt5Adapter 对齐） ----------------

    def connect(self) -> bool:
        return self.start()

    def ensure_connected(self) -> bool:
        if not self.alive:
            return self.start()
        return True

    def disconnect(self) -> None:
        self.stop()

    @property
    def connected(self) -> bool:
        return self.alive

    @property
    def last_error(self) -> tuple[int, str] | None:
        return self._last_error

    def load_spec(self) -> Mt5Spec | None:
        res = self.call("spec")
        if not res.get("ok"):
            log.error("[%s] 读取规格失败: %s", self.name, res.get("error"))
            self._last_error = (-1, str(res.get("error")))
            return None
        s = res["spec"]
        spec = Mt5Spec(
            symbol=s["symbol"],
            digits=int(s["digits"]),
            point=float(s["point"]),
            trade_contract_size=float(s["trade_contract_size"]),
            volume_min=float(s["volume_min"]),
            volume_max=float(s["volume_max"]),
            volume_step=float(s["volume_step"]),
            trade_tick_value=float(s["trade_tick_value"]),
            trade_tick_size=float(s["trade_tick_size"]),
            spread=int(s["spread"]),
            filling_mode=int(s["filling_mode"]),
            swap_long=float(s["swap_long"]),
            swap_short=float(s["swap_short"]),
            swap_mode=int(s["swap_mode"]),
            raw=s,
        )
        self._spec = spec
        log.info(
            "[%s] 规格 %s: 1手=%.4f盎司 min=%.4f手 step=%.4f spread=%d filling=%d swap_long=%.2f",
            self.name, spec.symbol, spec.trade_contract_size, spec.volume_min,
            spec.volume_step, spec.spread, spec.filling_mode, spec.swap_long,
        )
        return spec

    @property
    def spec(self) -> Mt5Spec | None:
        return self._spec

    def check_swap_expectation(self) -> tuple[bool, str]:
        """校验是否免息账号。返回 (是否匹配, 说明)。"""
        spec = self._spec
        if spec is None:
            return True, "规格未加载，跳过校验"
        expected = float(getattr(self.cfg, "expect_swap_long", 0.0))
        tol = float(getattr(self.cfg, "swap_tolerance", 0.001))
        actual = spec.swap_long
        if abs(actual - expected) <= tol:
            return True, f"swap_long={actual:.4f}，符合预期"
        per_oz_night = actual * spec.point / spec.trade_contract_size
        per_oz_year = per_oz_night * 365
        return False, (
            f"swap_long={actual:.2f} 点（非预期 {expected}）"
            f" ≈ {per_oz_night:+.6f} USD/盎司/夜 ≈ {per_oz_year:+.3f} USD/盎司/年"
        )

    def tick(self) -> Mt5Tick | None:
        try:
            res = self.call("tick", timeout=15.0)
        except Mt5WorkerError as e:
            log.error("[%s] 取 tick 失败: %s", self.name, e)
            self._last_error = (-1, str(e))
            return None
        if not res.get("ok"):
            self._last_error = (-1, str(res.get("error")))
            return None
        t = res["tick"]
        # 仅在 tick 时间前进时才更新时钟偏移：休市/断流时旧 tick 反复返回，
        # 若每次都更新偏移会把陈旧行情补偿成「新鲜」，绕过 stale 冻结
        if int(t["ts"]) != self._last_tick_ts:
            self.clock.update(int(t["ts"]), time.time())
            self._last_tick_ts = int(t["ts"])
        return Mt5Tick(ts=int(t["ts"]), bid=float(t["bid"]), ask=float(t["ask"]), spread=0)

    def tick_utc(self) -> tuple[Mt5Tick | None, int | None]:
        """取 tick 并同时返回换算后的 UTC 时间戳。"""
        t = self.tick()
        if t is None:
            return None, None
        return t, self.clock.to_utc(t.ts)

    def account(self) -> Mt5Account | None:
        try:
            res = self.call("account")
        except Mt5WorkerError as e:
            log.error("[%s] 取账户失败: %s", self.name, e)
            self._last_error = (-1, str(e))
            return None
        if not res.get("ok"):
            self._last_error = (-1, str(res.get("error")))
            return None
        a = res["account"]
        return Mt5Account(
            login=int(a["login"]), server=a["server"], currency=a["currency"],
            balance=float(a["balance"]), equity=float(a["equity"]), margin=float(a["margin"]),
            margin_free=float(a["margin_free"]), leverage=int(a["leverage"]),
        )

    def positions(self, symbol: str | None = None, only_ours: bool = True) -> list[Mt5Position]:
        try:
            res = self.call("positions", {"symbol": symbol, "only_ours": only_ours})
        except Mt5WorkerError as e:
            log.warning("[%s] positions 失败: %s", self.name, e)
            return []
        if not res.get("ok"):
            log.warning("[%s] positions 失败: %s", self.name, res.get("error"))
            return []
        out = []
        for p in res.get("positions", []):
            out.append(Mt5Position(
                ticket=int(p["ticket"]), symbol=p["symbol"], volume=float(p["volume"]),
                price_open=float(p["price_open"]), sl=float(p.get("sl", 0.0)),
                tp=float(p.get("tp", 0.0)), profit=float(p.get("profit", 0.0)),
                comment=p.get("comment", ""), magic=int(p.get("magic", 0)),
                type=int(p.get("type", 0)),
            ))
        return out

    def net_volume(self, symbol: str | None = None) -> float:
        return sum(p.volume for p in self.positions(symbol))

    def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        res = self.call("orders", {"symbol": symbol})
        if not res.get("ok"):
            return []
        return res.get("orders", [])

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
        limit: bool = False,
    ) -> tuple[bool, str, int]:
        """下单。price=None/0 表示市价单。"""
        res = self.call("order_send", {
            "symbol": symbol, "side": side, "volume": float(volume),
            "price": float(price or 0.0), "sl": float(sl or 0.0), "tp": float(tp or 0.0),
            "comment": comment, "deviation": deviation, "limit": limit,
            "magic": int(getattr(self.cfg, "magic", 0)),
        })
        ok = bool(res.get("ok"))
        retcode = int(res.get("retcode", -1))
        msg = str(res.get("comment") or res.get("error") or "")
        if not ok:
            log.error("[%s] 下单失败: %s (retcode=%s)", self.name, msg, retcode)
        return ok, msg, retcode

    def close_position(self, ticket: int, symbol: str | None = None,
                       comment: str = "hedge_close") -> tuple[bool, str]:
        res = self.call("close_position", {"ticket": ticket, "symbol": symbol, "comment": comment})
        ok = bool(res.get("ok"))
        return ok, str(res.get("comment") or res.get("error") or "")

    def wait_for_position(
        self, target_volume: float, symbol: str | None = None, timeout_s: float = 10.0
    ) -> tuple[bool, float]:
        deadline = time.time() + timeout_s
        net = self.net_volume(symbol)
        while time.time() < deadline:
            net = self.net_volume(symbol)
            if abs(net) >= abs(target_volume) - 1e-9:
                return True, net
            time.sleep(0.3)
        return False, net

    def deals_between(self, since_ts: int, until_ts: int) -> list[dict[str, Any]]:
        res = self.call("deals", {"since_ts": since_ts, "until_ts": until_ts})
        if not res.get("ok"):
            return []
        return res.get("deals", [])

    def list_symbols(self) -> list[dict[str, Any]]:
        """列出终端全部品种（探测 GC 品种代码用）。"""
        res = self.call("symbols", timeout=60.0)
        if not res.get("ok"):
            log.error("[%s] symbols 失败: %s", self.name, res.get("error"))
            return []
        return res.get("symbols", [])
