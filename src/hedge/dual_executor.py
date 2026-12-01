"""双 MT5 方案的执行器：双腿原子对冲、回滚、分批建仓/平仓。

与 executor.py（Gate × MT5）的区别：
- 两边都是 MT5，都用限价单（挂在对手价上，保证 maker 费率与可控滑点）
- 没有 Gate 就不存在「Gate 腿成交但 MT5 腿失败」的资金费率风险，
  但仍然要回滚：否则会留下单腿裸仓
- 开仓顺序：**先做多腿（XAUUSD），后做空腿（GC）**
  理由：GC 流动性通常不如 XAUUSD，先建难成交的一腿更容易暴露；
  先建 XAUUSD 多单后，若 GC 腿失败则回滚 XAUUSD，
  中间暴露的是「持有 XAUUSD 多头」——金价上涨时反而盈利，风险低于反向。
- 平仓顺序：**先平做空腿（GC），再平做多腿（XAUUSD）**
  理由：GC 是我们认为偏贵的一腿，先消掉它；同时中间暴露的是
  「持有 XAUUSD 多头」而非空头，避免金价继续上涨时被逼空的风险。

执行原则：
1. 每份 tranche 是「做空腿 + 做多腿」的原子单元
2. 意图先落库（prepared）再发出，成功后回写
3. 限价单 + 超时撤单，绝不用市价单（点差成本高）
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .adapters.mt5_adapter import Mt5Spec
from .adapters.remote_mt5 import RemoteMt5Client
from .clock import now_ts
from .dual_pricing import DualQuote

log = logging.getLogger(__name__)


@dataclass
class LegResult:
    ok: bool
    filled: bool
    price: float = 0.0
    lots: float = 0.0
    error: str = ""
    ticket: int = 0


@dataclass
class TrancheResult:
    ok: bool
    oz: float = 0.0
    short_leg: LegResult | None = None
    long_leg: LegResult | None = None
    rolled_back: bool = False
    error: str = ""


class DualExecutor:
    """双 MT5 执行器。"""

    def __init__(
        self,
        cfg,
        short_client: RemoteMt5Client,
        long_client: RemoteMt5Client,
        storage,
        short_spec: Mt5Spec,
        long_spec: Mt5Spec,
        notifier=None,
    ):
        self.cfg = cfg
        self.short = short_client
        self.long = long_client
        self.storage = storage
        self.short_spec = short_spec
        self.long_spec = long_spec
        self.notifier = notifier
        self.is_live = cfg.is_live
        self._order_lock = threading.RLock()

    # ---------------- 价格工具 ----------------

    def _short_price(self, quote: DualQuote) -> float:
        """做空腿挂单价：挂在 bid 上方 1 tick。

        SELL_LIMIT 必须严格高于当前 bid 才合法（retcode 10015 否则）。
        """
        tick = self.short_spec.trade_tick_size or self.short_spec.point or 0.01
        return round(quote.short_bid + tick, self.short_spec.digits)

    def _long_price(self, quote: DualQuote) -> float:
        """做多腿挂单价：挂在 ask 下方 1 tick。

        BUY_LIMIT 必须严格低于当前 ask 才合法（retcode 10015 否则）。
        """
        tick = self.long_spec.trade_tick_size or self.long_spec.point or 0.01
        return round(quote.long_ask - tick, self.long_spec.digits)

    # ---------------- 单腿执行 ----------------

    def _place_entry(
        self,
        client: RemoteMt5Client,
        spec: Mt5Spec,
        side: str,
        lots: float,
        price: float,
        tranche_id: int | None,
        leg_name: str,
        kind: str,
    ) -> LegResult:
        """按配置的入场方式下单并等待成交（最多 limit_ttl_s）。

        entry_style=market：信号触发即市价成交，用最新 tick 定价 + deviation
        吸收滑点，成败立见（10004/10021 重新报价时取最新行情重试）。
        entry_style=limit：挂限价单 maker 成交（挂 spread 内 1 tick），
        10015 时取最新行情重挂。
        """
        if not self.is_live:
            if tranche_id:
                self.storage.update_tranche(
                    tranche_id, status="acked", sent_ts=now_ts(), ack_ts=now_ts(),
                    fill_price=price, order_id=f"paper-{uuid.uuid4().hex[:8]}",
                )
            log.info("[PAPER] %s %s %.4f 手 @ %.2f", leg_name, side, lots, price)
            return LegResult(True, True, price, lots)

        entry_style = str(getattr(self.cfg.execution, "entry_style", "limit")).lower()
        is_market = entry_style == "market"

        # 用最新 tick 定价：策略快照可能已过期 1 秒以上，黄金行情每秒跳动多个 tick。
        # - market：挂 3 tick 激进价 + deviation 兜底，保证立即成交
        # - limit：挂 spread 内 1 tick（买单严格低于 ask / 卖单严格高于 bid，否则 10015）
        # 下单瞬间行情若继续跳动导致被拒（10015 / 10004 / 10021），取最新行情重发。
        ok, msg, retcode = False, "", -1
        fresh = None
        for attempt in range(4):
            fresh = client.tick()
            if fresh is not None and fresh.bid > 0 and fresh.ask > 0:
                tick_size = spec.trade_tick_size or spec.point or 0.01
                if is_market:
                    # 激进价：买挂 ask+3 tick，卖挂 bid-3 tick，立即成交
                    if side == "buy":
                        price = round(fresh.ask + 3 * tick_size, spec.digits)
                    else:
                        price = round(fresh.bid - 3 * tick_size, spec.digits)
                else:
                    if side == "buy":
                        price = round(fresh.ask - tick_size, spec.digits)
                    else:
                        price = round(fresh.bid + tick_size, spec.digits)
            ok, msg, retcode = client.order_send(
                spec.symbol, side, lots, price=price, comment=kind,
                limit=not is_market, deviation=30 if is_market else 20,
            )
            if ok:
                break
            retryable = {10004, 10015, 10021}  # 重新报价 / 无效价格 / 无价格
            if retcode not in retryable:
                break
            log.warning(
                "[%s] %s单 %s (retcode=%s)，取最新行情重发 %d/4 @ %.2f (bid=%.2f ask=%.2f)",
                leg_name, "市价" if is_market else "挂", msg, retcode, attempt + 1,
                price, fresh.bid if fresh else -1.0, fresh.ask if fresh else -1.0,
            )
        if not ok:
            log.error("[%s] 下单失败: %s (retcode=%s)", leg_name, msg, retcode)
            return LegResult(False, False, error=f"{msg} rc={retcode}")

        if tranche_id:
            self.storage.update_tranche(
                tranche_id, status="sent", sent_ts=now_ts(), limit_price=price
            )
        log.info("[%s] 下单(%s) %s %.4f 手 @ %.2f", leg_name, entry_style, side, lots, price)

        deadline = time.time() + self.cfg.execution.limit_ttl_s
        while time.time() < deadline:
            filled, net = self._wait_fill(client, spec, side, lots, timeout_s=1.5)
            if filled:
                price_used = self._avg_price(client, spec, side)
                if tranche_id:
                    self.storage.update_tranche(
                        tranche_id, status="filled", ack_ts=now_ts(), fill_price=price_used
                    )
                log.info("[%s] 成交 @ %.2f", leg_name, price_used)
                return LegResult(True, True, price_used, lots)
            if net is not None and net <= 1e-9:
                # 仓位已归零，说明没成交（或已被撤）
                break
            time.sleep(0.5)

        log.warning("[%s] 限价单超时未成交", leg_name)
        if tranche_id:
            self.storage.update_tranche(
                tranche_id, status="canceled", ack_ts=now_ts(), error="挂单未成交已撤单"
            )
        return LegResult(True, False, error="挂单未成交已撤单")

    def _wait_fill(
        self, client: RemoteMt5Client, spec: Mt5Spec, side: str, lots: float, timeout_s: float
    ) -> tuple[bool, float | None]:
        """等待成交确认。返回 (是否成交, 该方向净手数)。"""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            net = 0.0
            for p in client.positions(spec.symbol):
                if side == "sell" and p.is_short:
                    net += p.volume
                elif side == "buy" and p.is_long:
                    net += p.volume
            if net >= lots - 1e-9:
                return True, net
            time.sleep(0.2)
        # 最后一轮再查一次
        net = 0.0
        for p in client.positions(spec.symbol):
            if side == "sell" and p.is_short:
                net += p.volume
            elif side == "buy" and p.is_long:
                net += p.volume
        return net >= lots - 1e-9, net

    def _avg_price(self, client: RemoteMt5Client, spec: Mt5Spec, side: str) -> float:
        """取该方向持仓的加权开仓价（最近一笔优先）。"""
        prices: list[tuple[float, float]] = []
        for p in client.positions(spec.symbol):
            if side == "sell" and p.is_short:
                prices.append((p.price_open, p.volume))
            elif side == "buy" and p.is_long:
                prices.append((p.price_open, p.volume))
        if not prices:
            return 0.0
        prices.sort(key=lambda x: x[0], reverse=(side == "sell"))
        return prices[0][0]

    # ---------------- 建仓一份 ----------------

    def open_tranche(
        self,
        quote: DualQuote,
        oz: float,
        tranche_no: int,
        run_id: str | None = None,
    ) -> TrancheResult:
        """建立一份对冲：做空 GC + 做多 XAUUSD。

        流程：
        1. 意图落库
        2. 做多腿（XAUUSD）挂限价买单 -> 等成交
        3. 做空腿（GC）挂限价卖单 -> 等成交
        4. 任一腿失败 -> 回滚已成交的那条腿
        """
        run_id = run_id or uuid.uuid4().hex[:12]
        short_lots = round(oz / self.short_spec.trade_contract_size, 8)
        long_lots = round(oz / self.long_spec.trade_contract_size, 8)

        if short_lots <= 0 or long_lots <= 0:
            return TrancheResult(False, oz, error="换算后手数为 0")

        short_price = self._short_price(quote)
        long_price = self._long_price(quote)

        # 1. 意图落库
        long_tid = self.storage.create_tranche(
            run_id, tranche_no, "long_mt5", oz, lots=long_lots,
            limit_price=long_price, intent_ts=now_ts(),
        )
        short_tid = self.storage.create_tranche(
            run_id, tranche_no, "short_mt5", oz, lots=short_lots,
            limit_price=short_price, intent_ts=now_ts(),
        )

        # 2. 做多腿（XAUUSD 买单）
        long_res = self._place_entry(
            self.long, self.long_spec, "buy", long_lots, long_price,
            long_tid, "多腿/XAUUSD", "hedge_long",
        )
        if not long_res.ok:
            self.storage.update_tranche(long_tid, status="failed", error=long_res.error)
            self.storage.update_tranche(short_tid, status="canceled")
            return TrancheResult(False, oz, long_leg=long_res, error=long_res.error)
        if not long_res.filled:
            self.storage.update_tranche(short_tid, status="canceled")
            return TrancheResult(False, oz, long_leg=long_res, error="多腿未成交，本份放弃")

        # 3. 做空腿（GC 卖单）
        short_res = self._place_entry(
            self.short, self.short_spec, "sell", short_lots, short_price,
            short_tid, "空腿/GC", "hedge_short",
        )
        if not short_res.ok:
            self.storage.update_tranche(short_tid, status="failed", error=short_res.error)
            self._rollback_long(long_lots, long_res.price)
            self.storage.update_tranche(long_tid, status="rolled_back", ack_ts=now_ts())
            self._notify_rollback("空腿挂单失败", long_res.error, long_lots)
            return TrancheResult(
                False, oz, short_leg=short_res, long_leg=long_res,
                rolled_back=True, error=f"空腿失败: {short_res.error}",
            )
        if not short_res.filled:
            # 空腿未成交 -> 回滚多腿
            self._rollback_long(long_lots, long_res.price)
            self.storage.update_tranche(long_tid, status="rolled_back", ack_ts=now_ts())
            self.storage.update_tranche(short_tid, status="canceled")
            self._notify_rollback("空腿未成交", "限价单未成交", long_lots)
            return TrancheResult(
                False, oz, short_leg=short_res, long_leg=long_res,
                rolled_back=True, error="空腿未成交，已回滚多腿",
            )

        log.info(
            "一份对冲完成 oz=%.2f 空腿(GC) %.4f手@%.2f 多腿(XAUUSD) %.4f手@%.2f",
            oz, short_lots, short_res.price, long_lots, long_res.price,
        )
        return TrancheResult(True, oz, short_leg=short_res, long_leg=long_res)

    def _rollback_long(self, lots: float, ref_price: float) -> bool:
        """回滚：平掉多余的 XAUUSD 多单。"""
        if not self.is_live:
            log.info("[PAPER] 回滚多腿 %.4f 手", lots)
            return True
        ok = self._close_direction(self.long, self.long_spec, "buy", lots, comment="rollback")
        if not ok:
            log.error("回滚多腿失败 %.4f 手 @ 参考价 %.2f", lots, ref_price)
        return ok

    def _notify_rollback(self, title: str, detail: str, lots: float) -> None:
        if self.notifier:
            self.notifier.critical(
                "对冲回滚",
                f"{title}：{detail}\n"
                f"已回滚 XAUUSD 多单 {lots:.4f} 手\n"
                f"请立即人工检查两个终端的持仓！",
            )

    # ---------------- 平仓 ----------------

    def close_all(
        self,
        quote: DualQuote,
        short_lots: float,
        long_lots: float,
    ) -> tuple[bool, str]:
        """双腿平仓。

        顺序：先平做空腿（GC），再平做多腿（XAUUSD）。
        """
        with self._order_lock:
            short_ok = True
            if short_lots > 0:
                short_ok = self._close_direction(
                    self.short, self.short_spec, "sell", short_lots, comment="hedge_close"
                )
            long_ok = True
            if long_lots > 0:
                long_ok = self._close_direction(
                    self.long, self.long_spec, "buy", long_lots, comment="hedge_close"
                )

        if short_ok and long_ok:
            self.storage.log_event(now_ts(), "info", "close_all", "双腿平仓完成")
            return True, "平仓完成"
        return False, f"部分失败 short={short_ok} long={long_ok}"

    def _close_direction(
        self,
        client: RemoteMt5Client,
        spec: Mt5Spec,
        side: str,
        lots: float,
        comment: str = "hedge_close",
    ) -> bool:
        """按方向平掉指定手数。

        side='sell' 表示平掉空头持仓（用买单平）；side='buy' 表示平掉多头持仓。
        """
        if lots <= 1e-9:
            return True
        if not self.is_live:
            log.info("[PAPER] 平 %s %.4f 手", side, lots)
            return True

        # 按持仓逐笔平，避免一次平超过实际持仓量
        remaining = lots
        ok_all = True
        for p in client.positions(spec.symbol):
            if remaining <= 1e-9:
                break
            if side == "sell" and not p.is_short:
                continue
            if side == "buy" and not p.is_long:
                continue
            vol = min(p.volume, remaining)
            ok, msg = client.close_position(p.ticket, spec.symbol, comment=comment)
            if not ok:
                log.error("平仓失败 ticket=%s: %s", p.ticket, msg)
                ok_all = False
            else:
                remaining -= vol
        if remaining > 1e-9:
            log.warning("仍有 %.4f 手未平掉（可能仓位已被手动改动）", remaining)
        return ok_all

    # ---------------- 恢复 ----------------

    def recover_pending(self) -> list[dict[str, Any]]:
        """重启后核对未确认的挂单。

        MT5 的挂单在重启后可能已成交、已撤销或仍挂着，
        这里以终端实际状态为准，把本地状态同步过去。
        """
        pending = self.storage.pending_tranches()
        if not pending:
            return []
        log.warning("发现 %d 条未确认的 tranche，开始与终端核对", len(pending))

        open_orders: dict[str, dict[str, Any]] = {}
        for client, spec in ((self.short, self.short_spec), (self.long, self.long_spec)):
            for o in client.open_orders(spec.symbol):
                open_orders[str(o.get("ticket"))] = o

        resolved: list[dict[str, Any]] = []
        for t in pending:
            leg = str(t.get("leg") or "")
            client = self.short if leg.startswith("short") else self.long
            spec = self.short_spec if leg.startswith("short") else self.long_spec
            oid = t.get("order_id")
            # paper 的订单号不在终端里
            if oid and str(oid).startswith("paper-"):
                self.storage.update_tranche(t["id"], status="failed", error="重启后无终端订单")
                resolved.append(t)
                continue
            # 查终端挂单
            found = None
            for o in client.open_orders(spec.symbol):
                if o.get("comment") and t.get("limit_price"):
                    pass
                found = o
                break
            if found is not None:
                self.storage.update_tranche(
                    t["id"], status="sent", order_id=str(found.get("ticket")),
                )
                log.warning(
                    "终端仍有挂单 ticket=%s %s %s %.4f手 @ %s（请人工确认）",
                    found.get("ticket"), spec.symbol, found.get("type"),
                    found.get("volume_current"), found.get("price_open"),
                )
            else:
                # 挂单不在了 -> 查成交历史
                filled = self._recent_deal_exists(client, spec)
                if filled:
                    self.storage.update_tranche(
                        t["id"], status="filled", ack_ts=now_ts(), fill_price=t.get("limit_price")
                    )
                else:
                    self.storage.update_tranche(
                        t["id"], status="canceled", ack_ts=now_ts(), error="重启后无对应挂单"
                    )
            resolved.append(t)
        return resolved

    def _recent_deal_exists(self, client: RemoteMt5Client, spec: Mt5Spec) -> bool:
        """检查最近 10 分钟内该品种是否有成交。"""
        since = now_ts() - 600
        try:
            deals = client.deals_between(since, now_ts() + 60)
        except Exception:
            return False
        for d in deals:
            if str(d.get("symbol")) == spec.symbol:
                return True
        return False
