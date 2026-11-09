"""日报生成：从 SQLite 汇总当日盈亏、费率、持仓。

用法：
    python scripts/report.py --days 1
    python scripts/report.py --days 7 --json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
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


def query(db: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/state.db")
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    db = ROOT / args.db
    if not db.exists():
        print(f"数据库不存在: {db}")
        return 1

    since = int(time.time()) - args.days * 86400

    pos = query(db, "SELECT * FROM positions WHERE id=1")
    funding = query(
        db, "SELECT COUNT(*) n, COALESCE(SUM(usdt),0) s FROM funding_ledger WHERE settlement_ts >= ?",
        (since,),
    )[0]
    costs = query(
        db, "SELECT kind, COALESCE(SUM(amount),0) s FROM cost_ledger WHERE ts >= ? GROUP BY kind",
        (since,),
    )
    events = query(
        db, "SELECT ts, level, kind, message FROM events WHERE ts >= ? ORDER BY ts DESC LIMIT 50",
        (since,),
    )
    spread = query(
        db, "SELECT s_signal, s_exec FROM spread_samples WHERE ts >= ? ORDER BY ts",
        (since,),
    )
    tranches = query(
        db, "SELECT status, COUNT(*) n FROM tranches WHERE intent_ts >= ? GROUP BY status",
        (since,),
    )

    p = dict(pos[0]) if pos else {}
    sigs = [r["s_signal"] for r in spread]

    out = {
        "period_days": args.days,
        "position": {
            "gate_oz": p.get("gate_oz", 0.0),
            "mt5_oz": p.get("mt5_oz", 0.0),
            "avg_entry_s_signal": p.get("avg_entry_s_signal", 0.0),
            "unrealized_pnl": p.get("unrealized_pnl", 0.0),
        },
        "funding": {
            "settlements": funding["n"],
            "total_usdt": funding["s"],
        },
        "costs": {r["kind"]: r["s"] for r in costs},
        "spread": {
            "samples": len(sigs),
            "mean": (sum(sigs) / len(sigs)) if sigs else 0.0,
            "min": min(sigs) if sigs else 0.0,
            "max": max(sigs) if sigs else 0.0,
        },
        "tranches": {r["status"]: r["n"] for r in tranches},
        "events": len(events),
    }

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print("=" * 60)
    print(f"对冲系统日报（近 {args.days} 天）")
    print(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
    print("=" * 60)
    print("\n【持仓】")
    print(f"  Gate 空头: {out['position']['gate_oz']:.2f} OZ")
    print(f"  MT5 多头:  {out['position']['mt5_oz']:.2f} OZ")
    print(f"  建仓价差:  {out['position']['avg_entry_s_signal']:+.3f} USD/OZ")
    print(f"  浮动盈亏:  {out['position']['unrealized_pnl']:+.2f} USD")

    print("\n【资金费率】")
    print(f"  结算次数: {out['funding']['settlements']}")
    print(f"  累计:     {out['funding']['total_usdt']:+.4f} USD")

    print("\n【成本】")
    if out["costs"]:
        for k, v in out["costs"].items():
            print(f"  {k}: {v:.4f} USD")
    else:
        print("  无")

    print("\n【价差统计】")
    print(f"  样本数: {out['spread']['samples']}")
    print(f"  均值:   {out['spread']['mean']:+.3f} USD/OZ")
    print(f"  区间:   {out['spread']['min']:+.3f} ~ {out['spread']['max']:+.3f}")

    print("\n【订单】")
    if out["tranches"]:
        for k, v in out["tranches"].items():
            print(f"  {k}: {v}")
    else:
        print("  无")

    print(f"\n【事件】{out['events']} 条")
    for e in events[:10]:
        ts = time.strftime("%m-%d %H:%M", time.gmtime(e["ts"]))
        print(f"  [{e['level']}] {ts} {e['kind']}: {e['message'][:80]}")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
