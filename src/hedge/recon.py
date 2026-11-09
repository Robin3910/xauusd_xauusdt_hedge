"""三方对账：本地 SQLite vs Gate 实际持仓 vs MT5 实际持仓。

长跑系统的生死线。每 recon_interval_s 执行一次 + 每次状态迁移前。
不一致时以交易所实际持仓为准重建本地状态，并告警。
"""
from __future__ import annotations

import logging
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
        return res
