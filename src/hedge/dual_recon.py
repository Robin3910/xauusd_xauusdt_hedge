"""双 MT5 方案的对账：本地 SQLite vs 两个终端的实际持仓。

长跑系统的生死线。每 recon_interval_s 执行一次 + 每次状态迁移前。
不一致时以终端实际持仓为准重建本地状态，并告警。

与 recon.py（Gate × MT5）的区别：
- 没有 Gate，没有孤儿挂单检测（MT5 的挂单由终端自身管理）
- 增加**两腿对等性检查**：两腿持仓量必须一致，否则就是裸仓
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .adapters.remote_mt5 import RemoteMt5Client
from .storage import Storage

log = logging.getLogger(__name__)


@dataclass
class DualReconResult:
    ok: bool
    local_short_oz: float
    local_long_oz: float
    actual_short_oz: float
    actual_long_oz: float
    diff_short_oz: float
    diff_long_oz: float
    message: str = ""

    @property
    def has_drift(self) -> bool:
        return abs(self.diff_short_oz) > 1e-6 or abs(self.diff_long_oz) > 1e-6

    @property
    def legs_unbalanced(self) -> bool:
        """两腿实际持仓量不一致（裸仓）。"""
        return abs(self.actual_short_oz - self.actual_long_oz) > 1e-6


class DualReconciler:
    def __init__(
        self,
        cfg,
        short_client: RemoteMt5Client,
        long_client: RemoteMt5Client,
        storage: Storage,
        short_spec,
        long_spec,
        notifier=None,
    ):
        self.cfg = cfg
        self.short = short_client
        self.long = long_client
        self.storage = storage
        self.short_spec = short_spec
        self.long_spec = long_spec
        self.notifier = notifier

    def run(self) -> DualReconResult:
        local = self.storage.get_dual_position()
        local_short_oz = float(local.get("short_oz", 0.0))
        local_long_oz = float(local.get("long_oz", 0.0))

        # 空腿（GC）实际持仓
        actual_short_oz = 0.0
        try:
            for p in self.short.positions(self.short_spec.symbol):
                if p.is_short:
                    actual_short_oz += p.volume * self.short_spec.trade_contract_size
        except Exception as e:
            log.warning("对账读取空腿持仓失败: %s", e)
            return DualReconResult(
                False, local_short_oz, local_long_oz, 0.0, 0.0, 0.0, 0.0,
                f"空腿持仓查询失败: {e}",
            )

        # 多腿（XAUUSD）实际持仓
        actual_long_oz = 0.0
        try:
            for p in self.long.positions(self.long_spec.symbol):
                if p.is_long:
                    actual_long_oz += p.volume * self.long_spec.trade_contract_size
        except Exception as e:
            log.warning("对账读取多腿持仓失败: %s", e)
            return DualReconResult(
                False, local_short_oz, local_long_oz, actual_short_oz, 0.0,
                0.0, 0.0, f"多腿持仓查询失败: {e}",
            )

        diff_short = actual_short_oz - local_short_oz
        diff_long = actual_long_oz - local_long_oz
        res = DualReconResult(
            True, local_short_oz, local_long_oz, actual_short_oz, actual_long_oz,
            diff_short, diff_long,
        )

        if res.has_drift:
            msg = (
                f"持仓不一致！本地 GC {local_short_oz:.2f}OZ / XAUUSD {local_long_oz:.2f}OZ，"
                f"实际 GC {actual_short_oz:.2f}OZ / XAUUSD {actual_long_oz:.2f}OZ，"
                f"差 GC {diff_short:+.2f}OZ / XAUUSD {diff_long:+.2f}OZ"
            )
            if not self.cfg.is_live and diff_short <= 0 and diff_long <= 0:
                # paper 模式：交易是模拟的，本地虚拟持仓多于交易所是预期
                log.info("[PAPER] 对账差异忽略（虚拟持仓多于终端）")
                res.ok = True
                res.message = "paper 模式保留虚拟持仓"
                return res
            log.error(msg)
            self.storage.log_event(
                int(time.time()), "critical", "recon_drift", msg,
                {"diff_short": diff_short, "diff_long": diff_long},
            )
            # 以终端实际持仓为准重建本地
            self.storage.update_dual_position(
                short_oz=actual_short_oz,
                long_oz=actual_long_oz,
                updated_at=int(time.time()),
            )
            res.ok = False
            res.message = msg
            if self.notifier:
                self.notifier.critical(
                    "持仓对账不一致", msg + "\n已按终端实际持仓重建本地状态，请人工确认。"
                )
        else:
            log.debug(
                "对账一致 GC %.2fOZ / XAUUSD %.2fOZ",
                actual_short_oz, actual_long_oz,
            )

        # 两腿对等性检查（即使与本地一致，两腿之间可能不等）
        if res.legs_unbalanced and res.actual_short_oz + res.actual_long_oz > 0:
            msg = (
                f"两腿持仓不等！GC {actual_short_oz:.2f}OZ vs "
                f"XAUUSD {actual_long_oz:.2f}OZ，"
                f"差 {actual_short_oz - actual_long_oz:+.2f}OZ（裸仓风险）"
            )
            log.error(msg)
            self.storage.log_event(
                int(time.time()), "critical", "legs_unbalanced", msg,
                {
                    "actual_short_oz": actual_short_oz,
                    "actual_long_oz": actual_long_oz,
                },
            )
            if self.notifier:
                self.notifier.critical("两腿持仓不等（裸仓）", msg, dedup_key="legs_unbalanced")
            res.ok = False
            if not res.message:
                res.message = msg

        return res
