"""程序入口。

用法：
    python -m hedge.main --mode live
    python -m hedge.main --mode paper
    python -m hedge.main --mode live --config config/config.yaml
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

# Windows 控制台默认 GBK -> 强制 UTF-8，避免中文/符号输出崩溃
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 保证 src 可导入
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hedge.adapters.gate_adapter import GateAdapter  # noqa: E402
from hedge.adapters.mt5_adapter import Mt5Adapter  # noqa: E402
from hedge.adapters.remote_mt5 import RemoteMt5Client  # noqa: E402
from hedge.config import load_config  # noqa: E402
from hedge.dual_engine import DualHedgeEngine  # noqa: E402
from hedge.engine import HedgeEngine  # noqa: E402
from hedge.monitor import Notifier  # noqa: E402
from hedge.storage import Storage  # noqa: E402


def setup_logging(log_dir: str, level: str) -> None:
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)
    # Windows 上旧进程被强杀后日志句柄可能延迟释放，重试几次
    fh = None
    last_exc: Exception | None = None
    for _ in range(5):
        try:
            fh = logging.FileHandler(log_path / "hedge.log", encoding="utf-8")
            break
        except PermissionError as e:
            last_exc = e
            time.sleep(1.0)
    if fh is None:
        raise last_exc  # type: ignore[misc]
    fmt = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        fh,
    ]
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO),
                        format=fmt, handlers=handlers, force=True)
    # 降低第三方日志噪音
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def main() -> int:
    ap = argparse.ArgumentParser(description="XAU_USDT/XAUUSD 对冲套利")
    ap.add_argument("--mode", choices=["live", "paper"], default=None, help="覆盖配置里的 mode")
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--secrets", default="config/secrets.env")
    ap.add_argument("--test-notify", action="store_true", help="只测试企业微信 webhook")
    ap.add_argument("--check", action="store_true", help="只做初始化检查，不进主循环")
    args = ap.parse_args()

    cfg = load_config(args.config, args.secrets, mode_override=args.mode)
    setup_logging(cfg.runtime.log_dir, cfg.runtime.log_level)
    log = logging.getLogger("main")

    if cfg.execution.allow_market_order:
        log.warning(
            "⚠ allow_market_order=true：taker 成本 6.27 USD/盎司 > 日内基差波动 std 3.2，"
            "使用市价单是负期望。建议保持 false。"
        )
    if cfg.sizing.gate_leverage > 5 and not cfg.legs.is_dual:
        log.warning(
            "⚠ gate_leverage=%sx（%s）：高杠杆下仓位规模由 hard_cap_notional_usd 决定，"
            "实际杠杆 = 硬上限名义 / Gate 权益。请确保权益足以覆盖硬上限名义（建议实际杠杆 ≤ 4x），"
            "否则金价单向波动会击穿 Gate 腿（MT5 腿的对冲收益在另一家券商，救不了 Gate 强平）。",
            cfg.sizing.gate_leverage, cfg.gate.margin_mode,
        )

    notifier = Notifier(cfg)
    if args.test_notify:
        ok = notifier.test()
        print("企业微信 webhook 测试:", "成功" if ok else "失败")
        return 0 if ok else 1

    mt5 = Mt5Adapter(cfg.mt5)
    gate = GateAdapter(cfg.gate)
    storage = Storage(cfg.abspath(cfg.runtime.db_path))

    if cfg.legs.is_dual:
        # ---- 双 MT5 方案：一个终端做空 GC，一个终端做多 XAUUSD ----
        log.info(
            "模式=dual_mt5 空腿 %s@%s / 多腿 %s@%s",
            cfg.legs.short_leg.symbol, cfg.legs.short_leg.terminal_path,
            cfg.legs.long_leg.symbol, cfg.legs.long_leg.terminal_path,
        )
        short_client = RemoteMt5Client(cfg.legs.short_leg, name="空腿/" + cfg.legs.short_leg.name)
        long_client = RemoteMt5Client(cfg.legs.long_leg, name="多腿/" + cfg.legs.long_leg.name)
        engine = DualHedgeEngine(cfg, short_client, long_client, storage, notifier)
    else:
        # ---- 原方案：Gate 永续空 + MT5 XAUUSD 多 ----
        log.info("模式=gate_mt5 Gate %s + MT5 %s", cfg.gate.contract, cfg.mt5.symbol)
        engine = HedgeEngine(cfg, mt5, gate, storage, notifier)

    if not engine.start():
        log.error("启动失败")
        storage.close()
        return 1

    if args.check:
        log.info("--check 模式：初始化成功，退出")
        engine.stop()
        storage.close()
        return 0

    def handle_signal(signum, frame):
        log.info("收到信号 %s，准备退出", signum)
        engine.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        engine.run_forever()
    finally:
        engine.stop()
        storage.close()
        log.info("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
