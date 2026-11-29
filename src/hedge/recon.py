"""三方对账：本地 SQLite vs Gate 实际持仓 vs MT5 实际持仓。

长跑系统的生死线。每 recon_interval_s 执行一次 + 每次状态迁移前。
不一致时以交易所实际持仓为准重建本地状态，并告警。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .adapters.gate_adapter import GateAdapter
from .adapters.mt5_adapter import Mt5Adapter, Mt5Spec
from .storage import Storage

log = logging.getLogger(__name__)


@dataclass
class ReconResult:
    ok: bool
    local_gate_oz: float
    local_mt5_oz: float
    actual_gate_oz: float
    actual_mt5_oz: float
    diff_gate_oz: float
    diff_mt5_oz: float
    message: str = ""

    @property
    def has_drift(self) -> bool:
        return abs(self.diff_gate_oz) > 1e-6 or abs(self.diff_mt5_oz) > 1e-6


class Reconciler:
    def __init__(self, cfg, gate: GateAdapter, mt5: Mt5Adapter, storage: Storage,
                 mt5_spec: Mt5Spec, gate_oz_per_contract: float = 0.0001,
                 notifier=None):
        self.cfg = cfg
        self.gate = gate
        self.mt5 = mt5
        self.storage = storage
        self.mt5_spec = mt5_spec
        self.gate_oz_per_contract = gate_oz_per_contract
        self.notifier = notifier

    def run(self) -> ReconResult:
        local = self.storage.get_position()
        local_gate_oz = float(local.get("gate_oz", 0.0))
        local_mt5_oz = float(local.get("mt5_oz", 0.0))

        # Gate 实际
        actual_gate_oz = 0.0
        try:
            positions = self.gate.get_positions()
            for p in positions:
                if p.size < 0:
                    actual_gate_oz += abs(p.size) * self.gate_oz_per_contract
        except Exception as e:
            log.warning("对账读取 Gate 持仓失败: %s", e)
            return ReconResult(False, local_gate_oz, local_mt5_oz, 0.0, 0.0,
                               0.0, 0.0, f"Gate 持仓查询失败: {e}")

        # MT5 实际
        actual_mt5_oz = 0.0
        try:
            for p in self.mt5.positions():
                if p.volume > 0:
                    actual_mt5_oz += p.volume * self.mt5_spec.trade_contract_size
        except Exception as e:
            log.warning("对账读取 MT5 持仓失败: %s", e)
            return ReconResult(False, local_gate_oz, local_mt5_oz, actual_gate_oz, 0.0,
                               0.0, 0.0, f"MT5 持仓查询失败: {e}")

        diff_gate = actual_gate_oz - local_gate_oz
        diff_mt5 = actual_mt5_oz - local_mt5_oz
        res = ReconResult(
            True, local_gate_oz, local_mt5_oz, actual_gate_oz, actual_mt5_oz,
            diff_gate, diff_mt5,
        )

        if res.has_drift:
            msg = (
                f"持仓不一致！本地 Gate {local_gate_oz:.2f}OZ / MT5 {local_mt5_oz:.2f}OZ，"
                f"实际 Gate {actual_gate_oz:.2f}OZ / MT5 {actual_mt5_oz:.2f}OZ，"
                f"差 Gate {diff_gate:+.2f}OZ / MT5 {diff_mt5:+.2f}OZ"
            )
            if not self.cfg.is_live and diff_gate <= 0 and diff_mt5 <= 0:
                # paper 模式：交易是模拟的，本地虚拟持仓多于交易所是预期，
                # 保留虚拟持仓，否则对账会把 paper 状态反复清零
                log.info("[PAPER] 对账差异忽略（虚拟持仓多于交易所: Gate %+.2fOZ / MT5 %+.2fOZ）",
                         diff_gate, diff_mt5)
                res.ok = True
                res.message = "paper 模式保留虚拟持仓"
                return res
            log.error(msg)
            self.storage.log_event(
                int(__import__("time").time()), "critical", "recon_drift", msg,
                {"diff_gate": diff_gate, "diff_mt5": diff_mt5},
            )
            # 以交易所实际为准重建本地
            self.storage.update_position(
                gate_oz=actual_gate_oz,
                mt5_oz=actual_mt5_oz,
                updated_at=int(__import__("time").time()),
            )
            res.ok = False
            res.message = msg
            if self.notifier:
                self.notifier.critical("持仓对账不一致", msg + "\n已按交易所实际持仓重建本地状态，请人工确认。")
        else:
            log.debug("对账一致 Gate %.2fOZ / MT5 %.2fOZ", actual_gate_oz, actual_mt5_oz)
        self._check_orphan_orders()
        return res

    def _check_orphan_orders(self) -> None:
        """孤儿挂单检测：Gate 上存在「本地无记录」的系统挂单（text 以 t- 开头）。

        来源：下单成功但引擎误判失败（如历史 201 响应 bug）会留下引擎
        不再管理的订单，成交后即裸仓。live 模式下按配置自动撤单。
        """
        try:
            open_orders = self.gate.get_open_orders()
        except Exception as e:
            log.warning("孤儿挂单检查：读取 Gate 挂单失败: %s", e)
            return
        if not open_orders:
            return
        known = self.storage.known_order_ids()
        unknown_system = [o for o in open_orders if o.text.startswith("t-") and o.id not in known]
        manual = [o for o in open_orders if not o.text.startswith("t-")]
        if manual:
            log.info("检测到 %d 条非系统挂单（text 无 t- 前缀，视为手动单，不处理）", len(manual))
        for o in unknown_system:
            msg = (
                f"孤儿挂单！Gate 存在本地无记录的系统订单 id={o.id} "
                f"{o.contract} size={o.size:.0f} @ {o.price:.2f}（text={o.text}）"
            )
            log.error(msg)
            self.storage.log_event(
                int(time.time()), "critical", "orphan_order", msg,
                {"order_id": o.id, "size": o.size, "price": o.price},
            )
            if self.cfg.is_live and self.cfg.recon.auto_cancel_orphan_orders:
                ok = self.gate.cancel_order(o.id)
                log.info("孤儿挂单自动撤单 %s: %s", o.id, "成功" if ok else "失败")
                msg += f"\n自动撤单：{'成功' if ok else '失败，请立即手动处理！'}"
            if self.notifier:
                self.notifier.critical("孤儿挂单检测", msg, dedup_key=f"orphan_{o.id}")
