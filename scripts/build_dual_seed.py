"""从两个 MT5 终端拉历史 15 分钟 bar，生成双 MT5 口径的基差预热文件。

用途：引擎启动时用 signal.seed_path 预热滚动窗口，免去 ~50 小时攒 bar。
口径与引擎实时一致：b = GC_mid − XAUUSD_mid（历史用收盘价近似 mid，点差是二阶小量）。

用法：
    python scripts/build_dual_seed.py                # 默认拉 320 根
    python scripts/build_dual_seed.py --bars 320
    python scripts/build_dual_seed.py --out data/dual_basis_15m.json

输出：JSON 数组 [{"t": utc_bar_open, "b": basis}, ...]，按 t 升序。
终端 server 时区偏移用最新 tick 时间与 UTC 的差值估算（圆整到 15 分钟），
两腿 bar 都换算成 UTC 后按时间对齐，只保留两腿都有的 bar。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import MetaTrader5 as mt5  # noqa: E402

from hedge.config import load_config  # noqa: E402

TIMEFRAME = mt5.TIMEFRAME_M15
BAR_SEC = 900


def _round_offset(raw: float) -> int:
    """server 时间偏移（秒）圆整到 15 分钟整倍数，保证 bar 边界对齐。"""
    return int(round(raw / BAR_SEC)) * BAR_SEC


def fetch_leg(path: str, symbol: str, bars: int) -> tuple[dict[int, float], str]:
    """连接终端，返回 {utc_bar_open: close} 与诊断信息。"""
    if not mt5.initialize(path=path, portable=True, timeout=60000):
        raise RuntimeError(f"initialize 失败: {path} {mt5.last_error()}")
    try:
        acct = mt5.account_info()
        if acct is None:
            raise RuntimeError(f"读不到账户信息: {mt5.last_error()}")

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"读不到 {symbol} tick: {mt5.last_error()}（是否未订阅市场报价？）")
        offset = _round_offset(tick.time - time.time())

        rates = mt5.copy_rates_from_pos(symbol, TIMEFRAME, 0, bars)
        if rates is None or len(rates) == 0:
            # 历史不足时退回按时间范围拉最近 10 天
            from datetime import datetime, timedelta, timezone
            rates = mt5.copy_rates_range(
                symbol, TIMEFRAME,
                datetime.now(timezone.utc) - timedelta(days=10),
                datetime.now(timezone.utc),
            )
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"拉不到 {symbol} 历史 bar: {mt5.last_error()}")

        out: dict[int, float] = {}
        for r in rates:
            t_utc = int(r["time"]) - offset
            if r["close"] > 0:
                out[t_utc] = float(r["close"])
        info = (f"{acct.login}@{acct.server} {len(rates)} 根 "
                f"offset={offset / 3600:+.1f}h UTC 范围 "
                f"{min(out)}~{max(out)} ({len(out)} 根)")
        return out, info
    finally:
        mt5.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--secrets", default="config/secrets.env")
    ap.add_argument("--bars", type=int, default=320)
    ap.add_argument("--out", default="data/dual_basis_15m.json")
    args = ap.parse_args()

    cfg = load_config(args.config, args.secrets)
    short, long = cfg.legs.short_leg, cfg.legs.long_leg

    print(f"空腿 GC  : {short.symbol} @ {short.terminal_path}")
    print(f"多腿 XAU : {long.symbol} @ {long.terminal_path}")

    short_map, short_info = fetch_leg(short.terminal_path, short.symbol, args.bars)
    print(f"  空腿: {short_info}")
    long_map, long_info = fetch_leg(long.terminal_path, long.symbol, args.bars)
    print(f"  多腿: {long_info}")

    common = sorted(set(short_map) & set(long_map))
    cutoff = int(time.time()) // BAR_SEC * BAR_SEC  # 与引擎一致：剔除未收盘的当前 bar
    rows = [
        {"t": t, "b": round(short_map[t] - long_map[t], 6)}
        for t in common if t < cutoff
    ]

    out_p = ROOT / args.out
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    print(f"\n对齐后 {len(rows)} 根（剔除未收盘 bar），写入 {out_p}")
    if rows:
        print(f"  时间范围: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(rows[0]['t']))} ~ "
              f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(rows[-1]['t']))}")
        bs = [r["b"] for r in rows]
        print(f"  基差: 均值 {sum(bs) / len(bs):+.3f}  min {min(bs):+.3f}  max {max(bs):+.3f}")
    need = cfg.signal.window_bars
    if len(rows) < need:
        print(f"\n⚠ 只有 {len(rows)} 根 < 窗口 {need} 根，预热不完整。"
              f"建议 --bars 拉更多或等数据积累。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
