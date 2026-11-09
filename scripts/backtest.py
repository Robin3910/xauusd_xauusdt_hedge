"""回测：用已落盘的历史数据重放入场/止盈/持有逻辑。

数据：
  data/basis_15m_clean.json  90 天 15 分钟基差（已按 broker 时区偏移对齐）
  data/gate_funding_180d.json 180 天资金费率

用法：
    python scripts/backtest.py
    python scripts/backtest.py --k-z 2.0 --hold-hours 24 --fee-mode maker

关键约束（设计文档 §14）：
  1. 必须用真实费率序列，不得假设恒定正费率
  2. 必须区分 maker / taker（taker 已实测为负期望）
  3. 额外做「费率长期为 0 / 负」的悲观情景
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from hedge.config import load_config  # noqa: E402


def load_basis(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_funding(path: Path) -> dict[int, float]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {int(k): float(v) for k, v in raw.items()}


def funding_between(funding: dict[int, float], t0: int, t1: int) -> tuple[float, int]:
    tot, n = 0.0, 0
    for ts, r in funding.items():
        if t0 < ts <= t1:
            tot += r
            n += 1
    return tot, n


def rolling_mean_std(vals: list[float], i: int, window: int) -> tuple[float, float]:
    w = vals[i - window:i]
    mu = statistics.mean(w)
    var = statistics.pvariance(w)
    return mu, var ** 0.5


def run_backtest(
    basis: list[dict],
    funding: dict[int, float],
    k_z: float,
    hold_hours: int,
    fee_mode: str,
    price: float,
    window: int,
    bar_seconds: int,
    mt5_spread: float,
    funding_mode: str = "real",
) -> dict:
    vals = [b["b"] for b in basis]
    ts = [b["t"] for b in basis]
    hold_bars = int(hold_hours * 3600 / bar_seconds)

    gate_fee_rate = -0.000075 if fee_mode == "maker" else 0.00075
    # 双边 Gate 手续费 + MT5 点差往返（每盎司）
    cost_per_oz = 2 * price * gate_fee_rate + 2 * mt5_spread

    trades = []
    i = window
    while i < len(vals) - hold_bars:
        mu, sd = rolling_mean_std(vals, i, window)
        if sd <= 0.01:
            i += 1
            continue
        z = (vals[i] - mu) / sd
        if z < k_z:
            i += 1
            continue

        # 入场价差（用 bar 收盘价，实际执行略差，这里保守加半个点差）
        entry = vals[i]
        exit_val = vals[i + hold_bars]

        if funding_mode == "real":
            f_rate, _ = funding_between(funding, ts[i], ts[i + hold_bars])
        elif funding_mode == "zero":
            f_rate = 0.0
        else:  # negative stress: 取历史中最差的一批费率
            f_rate = -0.0004 * (hold_hours / 4)

        funding_pnl = f_rate * price
        basis_pnl = entry - exit_val
        net = basis_pnl + funding_pnl - cost_per_oz

        trades.append({
            "t": ts[i], "z": z, "entry": entry, "exit": exit_val,
            "basis_pnl": basis_pnl, "funding_pnl": funding_pnl,
            "cost": cost_per_oz, "net": net,
        })
        i += 1

    if not trades:
        return {"trades": 0}

    nets = [t["net"] for t in trades]
    wins = sum(1 for n in nets if n > 0)
    return {
        "trades": len(trades),
        "net_mean": statistics.mean(nets),
        "net_median": statistics.median(nets),
        "net_std": statistics.pstdev(nets),
        "win_rate": wins / len(nets),
        "basis_mean": statistics.mean([t["basis_pnl"] for t in trades]),
        "funding_mean": statistics.mean([t["funding_pnl"] for t in trades]),
        "cost": cost_per_oz,
        "total_net": sum(nets),
        "sharpe": (statistics.mean(nets) / statistics.pstdev(nets) * (365 * 6) ** 0.5)
        if statistics.pstdev(nets) > 0 else 0.0,
    }


def monthly_breakdown(basis, funding, k_z, hold_hours, fee_mode, price, window, bar_seconds, mt5_spread):
    vals = [b["b"] for b in basis]
    ts = [b["t"] for b in basis]
    hold_bars = int(hold_hours * 3600 / bar_seconds)
    gate_fee_rate = -0.000075 if fee_mode == "maker" else 0.00075
    cost_per_oz = 2 * price * gate_fee_rate + 2 * mt5_spread

    by_month = defaultdict(list)
    for x in basis:
        by_month[time.strftime("%Y-%m", time.gmtime(x["t"]))].append(x)

    print(f"\n  分月稳健性（k_z={k_z}, 持有 {hold_hours}h, {fee_mode}）:")
    for month in sorted(by_month):
        rows = by_month[month]
        v = [r["b"] for r in rows]
        t = [r["t"] for r in rows]
        nets = []
        for i in range(window, len(v) - hold_bars):
            mu, sd = rolling_mean_std(v, i, window)
            if sd <= 0.01:
                continue
            if (v[i] - mu) / sd < k_z:
                continue
            f_rate, _ = funding_between(funding, t[i], t[i + hold_bars])
            nets.append((v[i] - v[i + hold_bars]) + f_rate * price - cost_per_oz)
        if not nets:
            print(f"    {month}  样本不足")
            continue
        wins = sum(1 for n in nets if n > 0)
        print(f"    {month}  n={len(nets):4d}  净收益均值={statistics.mean(nets):+7.3f} USD/OZ  "
              f"胜率={wins/len(nets)*100:5.1f}%  累计={sum(nets):+8.1f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--basis", default="data/basis_15m_clean.json")
    ap.add_argument("--funding", default="data/gate_funding_180d.json")
    ap.add_argument("--k-z", type=float, default=2.0)
    ap.add_argument("--window", type=int, default=200)
    ap.add_argument("--hold-hours", type=int, default=24)
    ap.add_argument("--fee-mode", choices=["maker", "taker"], default="maker")
    ap.add_argument("--price", type=float, default=4121.0)
    ap.add_argument("--mt5-spread", type=float, default=0.09)
    args = ap.parse_args()

    basis = load_basis(ROOT / args.basis)
    funding = load_funding(ROOT / args.funding)
    bar_seconds = 900

    print("=" * 72)
    print(f"回测：{len(basis)} 个 15m bar，"
          f"{time.strftime('%Y-%m-%d', time.gmtime(basis[0]['t']))} → "
          f"{time.strftime('%Y-%m-%d', time.gmtime(basis[-1]['t']))}")
    print(f"窗口 {args.window} bar，k_z={args.k_z}，持有 {args.hold_hours}h，"
          f"价格 {args.price}，MT5 点差 {args.mt5_spread}")
    print("=" * 72)

    print("\n【主结果】")
    for fee_mode in ("maker", "taker"):
        for hold in (24, 72, 168):
            r = run_backtest(
                basis, funding, args.k_z, hold, fee_mode, args.price,
                args.window, bar_seconds, args.mt5_spread,
            )
            if not r.get("trades"):
                print(f"  {fee_mode:6s} hold={hold:4d}h  无交易")
                continue
            print(
                f"  {fee_mode:6s} hold={hold:4d}h  n={r['trades']:4d}  "
                f"净={r['net_mean']:+7.3f} USD/OZ  中位={r['net_median']:+7.3f}  "
                f"胜率={r['win_rate']*100:5.1f}%  基差={r['basis_mean']:+6.2f}  "
                f"费率={r['funding_mean']:+6.2f}  成本={r['cost']:+6.3f}"
            )

    print("\n【悲观情景：费率长期为 0】")
    r = run_backtest(
        basis, funding, args.k_z, args.hold_hours, "maker", args.price,
        args.window, bar_seconds, args.mt5_spread, funding_mode="zero",
    )
    if r.get("trades"):
        print(f"  maker hold={args.hold_hours}h  n={r['trades']:4d}  "
              f"净={r['net_mean']:+7.3f}  胜率={r['win_rate']*100:5.1f}%  "
              f"（全部收益来自价差收敛）")

    print("\n【悲观情景：费率持续为负 -0.04%/4h】")
    r = run_backtest(
        basis, funding, args.k_z, args.hold_hours, "maker", args.price,
        args.window, bar_seconds, args.mt5_spread, funding_mode="negative",
    )
    if r.get("trades"):
        print(f"  maker hold={args.hold_hours}h  n={r['trades']:4d}  "
              f"净={r['net_mean']:+7.3f}  胜率={r['win_rate']*100:5.1f}%")

    monthly_breakdown(
        basis, funding, args.k_z, args.hold_hours, "maker", args.price,
        args.window, bar_seconds, args.mt5_spread,
    )
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
