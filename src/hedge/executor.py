"""执行器：双腿原子对冲、回滚、分批建仓/平仓。

执行原则：
1. 每份 tranche 是「Gate 空头 + MT5 多头」的原子单元
2. Gate 腿成交后立刻建 MT5 对冲腿；MT5 失败 -> 立即反向平掉 Gate 腿（回滚）
3. 意图先落库（prepared）再发出，成功后回写
4. Gate 腿用限价单（maker 返佣），taker 负期望
5. 平仓顺序：先平 Gate 空头腿，再平 MT5 多头腿
   （Gate 是风险源，优先消掉；中间暴露纯多头现货，无害）
6. 费率节点守卫：建仓与常规平仓都避开节点；风控减仓不受限
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .adapters.gate_adapter import GateAdapter, GateContractSpec, GateError
from .adapters.mt5_adapter import Mt5Adapter, Mt5Spec
from .clock import now_ts
from .pricing import Quote
from .storage import Storage

log = logging.getLogger(__name__)


@dataclass
class LegResult:
    ok: bool
    filled: bool
    price: float = 0.0
    error: str = ""
    order_id: str = ""


@dataclass
class TrancheResult:
    ok: bool
    oz: float = 0.0
    gate_leg: LegResult | None = None
    mt5_leg: LegResult | None = None
    rolled_back: bool = False
    error: str = ""


class Executor:
    """下单执行器。live 模式下真实下单；paper 模式下只记意图。"""

    def __init__(
        self,
        cfg,
        gate: GateAdapter,
        mt5: Mt5Adapter,
        storage: Storage,
        gate_spec: GateContractSpec,
        mt5_spec: Mt5Spec,
        funding_manager,
        notifier=None,
    ):
        self.cfg = cfg
        self.gate = gate
        self.mt5 = mt5
        self.storage = storage
        self.gate_spec = gate_spec
        self.mt5_spec = mt5_spec
        self.funding = funding_manager
        self.notifier = notifier
        self.is_live = cfg.is_live
        self._order_lock = __import__("threading").Lock()

    # ---------------- 工具 ----------------

    def _gate_taker_fee(self) -> float:
        """有效 taker 费率：返佣比例生效后的真实成本。"""
        return self.gate_spec.taker_fee_rate * (1.0 - self.cfg.gate.fee_rebate_ratio)

    def _record_gate_fee(self, oz: float, price: float, maker: bool, kind: str) -> None:
        """把 Gate 腿的真实手续费记入 cost_ledger。

        有 maker 返佣特权时 maker 费率为负（收入）；没有则按 0 计。
        taker 按返佣比例折算。fee_paid 汇总进 PositionView，直接影响净浮盈。
        """
        if maker:
            rate = self.gate_spec.maker_fee_rate if self.cfg.gate.has_maker_rebate else 0.0
        else:
            rate = self._gate_taker_fee()
        amount = oz * price * rate
        self.storage.add_cost(
            now_ts(), kind, round(amount, 4),
            f"{oz:.2f}oz@{price:.2f} {'maker' if maker else 'taker'}",
        )

    def _gate_price(self, quote: Quote, side: str, offset_ticks: int) -> float:
        """挂单价格：side='short' 挂 bid 侧，side='long' 挂 ask 侧。

        offset_ticks: 负数=往更差方向（更容易成交），正数=往更好方向（可能不成交）
        Gate 撮合是 bid/ask 对，卖出只能成交在 bid 或更好。
        """
        tick_size = 0.01
        if side == "short":
            base = quote.gate_bid
            price = base + offset_ticks * tick_size
        else:
            base = quote.gate_ask
            price = base + offset_ticks * tick_size
        return round(price, 2)

    def _mt5_price(self, quote: Quote, side: str) -> float:
        """MT5 挂单价：买挂 ask，卖挂 bid。"""
        return round(quote.mt5_ask if side == "buy" else quote.mt5_bid, self.mt5_spec.digits)

    # ---------------- 单腿执行 ----------------

    def _place_gate_short(
        self, contracts: int, price: float, tranche_id: int | None, allow_market: bool
    ) -> LegResult:
        """挂限价空单并等待成交（最多 limit_ttl_s）。"""
        if not self.is_live:
            self.storage.update_tranche(
                tranche_id, status="acked", sent_ts=now_ts(), ack_ts=now_ts(),
                fill_price=price, order_id=f"paper-{uuid.uuid4().hex[:8]}",
            ) if tranche_id else None
            log.info("[PAPER] Gate 空单 %d 张 @ %.2f", contracts, price)
            self._record_gate_fee(
                contracts * self.gate_spec.quanto_multiplier, price, maker=True,
                kind="gate_entry",
            )
            return LegResult(True, True, price, order_id="paper")

        try:
            order = self.gate.place_limit_short(contracts, price, tif="gtc", text="hedge")
        except GateError as e:
            log.error("Gate 挂空单失败: %s", e)
            return LegResult(False, False, error=str(e))

        log.info("Gate 挂空单 id=%s %d张 @ %.2f", order.id, contracts, price)
        if tranche_id:
            self.storage.update_tranche(
                tranche_id, status="sent", order_id=order.id, sent_ts=now_ts(), limit_price=price
            )

        # 等待成交
        deadline = time.time() + self.cfg.execution.limit_ttl_s
        while time.time() < deadline:
            cur = self.gate.get_order(order.id)
            if cur is None:
                log.warning("Gate 订单 %s 查询失败", order.id)
                break
            if cur.is_filled:
                self.storage.update_tranche(tranche_id, status="filled", ack_ts=now_ts(),
                                            fill_price=cur.price) if tranche_id else None
                self._record_gate_fee(
                    contracts * self.gate_spec.quanto_multiplier, cur.price,
                    maker=True, kind="gate_entry",
                )
                return LegResult(True, True, cur.price, order_id=order.id)
            if not cur.is_open:
                log.info("Gate 订单 %s 状态 %s（未成交）", order.id, cur.status)
                break
            time.sleep(1.0)

        # 超时或未成交 -> 撤单
        self.gate.cancel_order(order.id)
        self.storage.update_tranche(tranche_id, status="canceled", ack_ts=now_ts()) if tranche_id else None
        return LegResult(True, False, error="挂单未成交已撤单", order_id=order.id)

    def _place_mt5_long(
        self, lots: float, price: float, tranche_id: int | None
    ) -> LegResult:
        """MT5 多单。MT5 无返佣，点差成本小，用市价确保成交。"""
        if not self.is_live:
            self.storage.update_tranche(
                tranche_id, status="acked", sent_ts=now_ts(), ack_ts=now_ts(),
                fill_price=price, order_id=f"paper-{uuid.uuid4().hex[:8]}",
            ) if tranche_id else None
            log.info("[PAPER] MT5 多单 %.4f 手 @ %.2f", lots, price)
            return LegResult(True, True, price, order_id="paper")

        ok, msg, retcode = self.mt5.order_send(
            self.mt5_spec.symbol, "buy", lots, price=None, comment="hedge"
        )
        if not ok:
            log.error("MT5 多单失败: %s (retcode=%s)", msg, retcode)
            return LegResult(False, False, error=f"{msg} rc={retcode}")

        # 确认成交
        reached, net = self.mt5.wait_for_position(
            self.mt5.net_volume() + lots, timeout_s=8.0
        )
        if not reached:
            return LegResult(False, False, error=f"MT5 成交未确认（净手数 {net:.4f}）")

        fill_price = price
        positions = self.mt5.positions()
        if positions:
            fill_price = positions[-1].price_open
        self.storage.update_tranche(
            tranche_id, status="filled", ack_ts=now_ts(), fill_price=fill_price
        ) if tranche_id else None
        return LegResult(True, True, fill_price)

    # ---------------- 建仓一份 ----------------

    def open_tranche(
        self,
        quote: Quote,
        oz: float,
        tranche_no: int,
        run_id: str | None = None,
    ) -> TrancheResult:
        """建立一份对冲：Gate 空头 + MT5 多头。

        流程：
        1. 意图落库
        2. Gate 挂限价空单 -> 等成交
        3. MT5 下多单对冲
        4. MT5 失败 -> 回滚 Gate 腿
        """
        run_id = run_id or uuid.uuid4().hex[:12]
        contracts = int(oz / self.gate_spec.quanto_multiplier)
        lots = round(oz / self.mt5_spec.trade_contract_size, 8)

        if contracts <= 0 or lots <= 0:
            return TrancheResult(False, oz, error="换算后张数或手数为 0")

        gate_price = self._gate_price(quote, "short", self.cfg.execution.entry_offset_ticks)
        mt5_price = self._mt5_price(quote, "buy")

        # 1. 意图落库
        gate_tid = self.storage.create_tranche(
            run_id, tranche_no, "gate_short", oz, contracts=contracts,
            lots=lots, limit_price=gate_price, intent_ts=now_ts(),
        )
        mt5_tid = self.storage.create_tranche(
            run_id, tranche_no, "mt5_long", oz, contracts=contracts,
            lots=lots, limit_price=mt5_price, intent_ts=now_ts(),
        )

        # 2. Gate 空头腿
        gate_res = self._place_gate_short(contracts, gate_price, gate_tid, False)
        if not gate_res.ok:
            self.storage.update_tranche(gate_tid, status="failed", error=gate_res.error)
            self.storage.update_tranche(mt5_tid, status="canceled")
            return TrancheResult(False, oz, gate_leg=gate_res, error=gate_res.error)

        if not gate_res.filled:
            self.storage.update_tranche(mt5_tid, status="canceled")
            return TrancheResult(False, oz, gate_leg=gate_res, error="Gate 腿未成交，本份放弃")

        # 3. MT5 多头腿
        mt5_res = self._place_mt5_long(lots, mt5_price, mt5_tid)
        if not mt5_res.ok:
            # 4. 回滚：立即平掉 Gate 空头腿
            log.error("MT5 对冲腿失败，回滚 Gate 空头腿 %d 张", contracts)
            rb = self._rollback_gate_short(contracts, gate_res.price)
            self.storage.update_tranche(mt5_tid, status="failed", error=mt5_res.error)
            self.storage.update_tranche(gate_tid, status="rolled_back", ack_ts=now_ts())
            self.storage.log_event(
                now_ts(), "critical", "roll_back",
                f"MT5 对冲腿失败，已回滚 Gate 空头 {contracts} 张",
                {"error": mt5_res.error, "rollback_ok": rb},
            )
            if self.notifier:
                self.notifier.critical(
                    "对冲回滚",
                    f"MT5 多单失败：{mt5_res.error}\n"
                    f"已尝试回滚 Gate 空头 {contracts} 张（回滚成功={rb}）\n"
                    f"请立即人工检查两边持仓！",
                )
            return TrancheResult(
                False, oz, gate_leg=gate_res, mt5_leg=mt5_res, rolled_back=True,
                error=f"MT5 对冲腿失败: {mt5_res.error}",
            )

        log.info(
            "一份对冲完成 oz=%.2f Gate %d张@%.2f MT5 %.4f手@%.2f",
            oz, contracts, gate_res.price, lots, mt5_res.price,
        )
        return TrancheResult(True, oz, gate_leg=gate_res, mt5_leg=mt5_res)

    def _rollback_gate_short(self, contracts: int, ref_price: float) -> bool:
        """回滚：市价平掉 Gate 空头腿。taker 成本（返佣后）记入账本。"""
        oz = contracts * self.gate_spec.quanto_multiplier
        if not self.is_live:
            log.info("[PAPER] 回滚 Gate 空单 %d 张", contracts)
            self._record_gate_fee(oz, ref_price, maker=False, kind="gate_rollback")
            return True
        try:
            order = self.gate.place_market_long(contracts, text="rollback")
            log.info("回滚市价买单 %s %d 张", order.id, contracts)
            self._record_gate_fee(oz, ref_price, maker=False, kind="gate_rollback")
            return True
        except GateError as e:
            log.error("回滚失败: %s", e)
            return False

    # ---------------- 平仓 ----------------

    def close_all(
        self,
        quote: Quote,
        gate_contracts: int,
        mt5_lots: float,
        force: bool = False,
    ) -> tuple[bool, str]:
        """双腿平仓。

        force=True 时跳过费率节点守卫（风控减仓）。
        顺序：先平 Gate 空头腿，再平 MT5 多头腿。
        """
        if not force and self.funding.is_blocked():
            return False, f"费率节点附近，暂缓平仓（{self.funding.describe()}）"

        with self._order_lock:
            # 1. Gate 空头腿（优先，风险源）
            gate_ok = True
            if gate_contracts > 0:
                gate_ok = self._close_gate_short(gate_contracts, quote)

            # 2. MT5 多头腿
            mt5_ok = True
            if mt5_lots > 0:
                mt5_ok = self._close_mt5_long(mt5_lots)

        if gate_ok and mt5_ok:
            self.storage.log_event(now_ts(), "info", "close_all", "双腿平仓完成")
            return True, "平仓完成"
        return False, f"部分失败 gate={gate_ok} mt5={mt5_ok}"

    def _close_gate_short(self, contracts: int, quote: Quote) -> bool:
        """平 Gate 空头腿。优先限价（maker 返佣）。"""
        if not self.is_live:
            log.info("[PAPER] 平 Gate 空单 %d 张", contracts)
            self._record_gate_fee(
                contracts * self.gate_spec.quanto_multiplier, quote.gate_ask,
                maker=True, kind="gate_exit",
            )
            return True
        # 平空 = 买入平仓。挂限价单在 ask 侧（能成交的最优价）
        price = round(quote.gate_ask, 2)
        try:
            order = self.gate.place_limit_long(contracts, price, tif="gtc", text="hedge_close")
        except GateError as e:
            log.error("Gate 平空挂单失败: %s", e)
            return False
        log.info("Gate 平空挂单 id=%s %d张 @ %.2f", order.id, contracts, price)

        deadline = time.time() + self.cfg.execution.limit_ttl_s
        while time.time() < deadline:
            cur = self.gate.get_order(order.id)
            if cur is None:
                break
            if cur.is_filled:
                log.info("Gate 平空成交 @ %.2f", cur.price)
                self._record_gate_fee(
                    contracts * self.gate_spec.quanto_multiplier, cur.price,
                    maker=True, kind="gate_exit",
                )
                return True
            if not cur.is_open:
                break
            time.sleep(1.0)

        # 未成交 -> 撤单改市价
        log.warning("Gate 平空限价单未成交，撤单改市价")
        self.gate.cancel_order(order.id)
        try:
            order = self.gate.place_market_long(contracts, text="hedge_close")
            log.info("Gate 平空市价单 %s", order.id)
            self._record_gate_fee(
                contracts * self.gate_spec.quanto_multiplier, quote.gate_ask,
                maker=False, kind="gate_exit_market",
            )
            return True
        except GateError as e:
            log.error("Gate 平空市价失败: %s", e)
            return False

    def _close_mt5_long(self, lots: float) -> bool:
        """平 MT5 多头腿。"""
        if not self.is_live:
            log.info("[PAPER] 平 MT5 多单 %.4f 手", lots)
            return True
        positions = self.mt5.positions()
        remaining = lots
        ok_all = True
        for p in positions:
            if p.volume <= 0 or remaining <= 1e-9:
                continue
            vol = min(p.volume, remaining)
            ok, msg = self.mt5.close_position(p.ticket)
            if not ok:
                log.error("MT5 平仓失败 ticket=%s: %s", p.ticket, msg)
                ok_all = False
            remaining -= vol
        return ok_all

    # ---------------- 恢复 ----------------

    def recover_pending(self) -> list[dict[str, Any]]:
        """重启后核对未确认的订单。"""
        pending = self.storage.pending_tranches()
        if not pending:
            return []
        log.warning("发现 %d 条未确认的 tranche，开始与交易所核对", len(pending))
        resolved: list[dict[str, Any]] = []
        for t in pending:
            oid = t.get("order_id")
            if not oid or oid.startswith("paper-"):
                self.storage.update_tranche(t["id"], status="failed", error="重启后无订单号")
                resolved.append(t)
                continue
            cur = self.gate.get_order(oid)
            if cur and cur.is_filled:
                self.storage.update_tranche(t["id"], status="filled", ack_ts=now_ts(),
                                            fill_price=cur.price)
                resolved.append(t)
            else:
                self.gate.cancel_order(oid)
                self.storage.update_tranche(t["id"], status="canceled", ack_ts=now_ts())
                resolved.append(t)
        return resolved
