"""运行时规格探测：核对 MT5 / Gate 实际规格与实时基差。

用法：
    python scripts/probe_specs.py
    python scripts/probe_specs.py --config config/config.yaml

设计文档 §13.2 步骤 4。VPS 上部署前必须跑一次，核对与文档 §3 是否一致。
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Windows 控制台默认 GBK，无法输出 ✓/✗ 等符号 -> 强制 UTF-8
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from hedge.adapters.gate_adapter import GateAdapter, GateError  # noqa: E402
from hedge.adapters.mt5_adapter import Mt5Adapter  # noqa: E402
from hedge.config import load_config  # noqa: E402
from hedge.clock import now_ts  # noqa: E402


def line() -> None:
    print("=" * 72)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--secrets", default="config/secrets.env")
    ap.add_argument("--samples", type=int, default=20, help="实时基差采样次数")
    ap.add_argument("--interval", type=float, default=2.0, help="采样间隔秒")
    args = ap.parse_args()

    cfg = load_config(args.config, args.secrets)
    ok = True

    # ---------------- MT5 ----------------
    line()
    print("【MT5】")
    mt5 = Mt5Adapter(cfg.mt5)
    if not mt5.connect():
        print("✗ 连接失败:", mt5.last_error)
        return 1
    spec = mt5.load_spec()
    if spec is None:
        print("✗ 读取规格失败（检查 symbol 名大小写）")
        return 1
    print(f"  symbol            = {spec.symbol}")
    print(f"  1 手 =             {spec.trade_contract_size} 盎司")
    print(f"  最小手数          = {spec.volume_min} 手 ({spec.min_oz} 盎司)")
    print(f"  手数步进          = {spec.volume_step}")
    print(f"  digits / point    = {spec.digits} / {spec.point}")
    print(f"  点差              = {spec.spread} 点")
    print(f"  filling_mode      = {spec.filling_mode}")
    print(f"  swap_long         = {spec.swap_long} (swap_mode={spec.swap_mode})")
    matched, detail = mt5.check_swap_expectation()
    print(f"  免息校验          = {'✓ ' + detail if matched else '✗ ' + detail}")

    acct = mt5.account()
    if acct:
        print(f"  账号              = {acct.login} @ {acct.server}")
        print(f"  balance/equity    = {acct.balance:.2f} / {acct.equity:.2f} {acct.currency}")
        print(f"  margin/free       = {acct.margin:.2f} / {acct.margin_free:.2f}")
        print(f"  leverage          = {acct.leverage}")
    pos = mt5.positions()
    print(f"  当前持仓          = {len(pos)} 笔")
    for p in pos:
        print(f"    #{p.ticket} {p.symbol} {p.volume}手 @ {p.price_open} profit={p.profit:.2f}")

    # ---------------- Gate ----------------
    line()
    print("【Gate】")
    gate = GateAdapter(cfg.gate)
    try:
        gspec = gate.get_contract()
    except GateError as e:
        print("✗ 合约信息获取失败:", e)
        return 1
    print(f"  合约              = {gspec.name}")
    print(f"  1 张 =             {gspec.quanto_multiplier} 盎司")
    print(f"  下单 size 整数    = {not gspec.enable_decimal}")
    print(f"  最小张数          = {gspec.order_size_min} ({gspec.min_oz} 盎司)")
    print(f"  maker 费率        = {gspec.maker_fee_rate*100:+.5f}%")
    print(f"  taker 费率        = {gspec.taker_fee_rate*100:+.5f}%")
    print(f"  维持保证金率      = {gspec.maintenance_rate*100:.3f}%")
    print(f"  最大杠杆          = {gspec.leverage_max}x")
    print(f"  资金费率间隔      = {gspec.funding_interval}s ({gspec.funding_interval//3600}h)")
    print(f"  下次结算          = {gspec.funding_next_apply}")
    print(f"  当前/预测费率     = {gspec.funding_rate*100:+.4f}% / {gspec.funding_rate_indicative*100:+.4f}%")
    print(f"  mark/last/index   = {gspec.mark_price} / {gspec.last_price} / {gspec.index_price}")

    ob = gate.get_order_book(limit=10)
    bids, asks = ob.get("bids") or [], ob.get("asks") or []
    if bids and asks:
        print(f"  最优 bid/ask      = {bids[0]['p']} / {asks[0]['p']}")
        print(f"  撮合价差          = {float(asks[0]['p']) - float(bids[0]['p']):.2f}")
        tb = sum(int(b["s"]) for b in bids)
        ta = sum(int(a["s"]) for a in asks)
        print(f"  10档累计 bid/ask  = {tb} / {ta} 张 ({tb*0.0001:.2f} / {ta*0.0001:.2f} 盎司)")

    if cfg.gate.has_credentials:
        try:
            gacct = gate.get_account()
            print(f"  账户 total        = {gacct.total:.2f} {gacct.currency}")
            print(f"  账户 equity       = {gacct.equity:.2f}")
            print(f"  可用              = {gacct.available:.2f}")
            print(f"  持仓保证金        = {gacct.position_margin:.2f}")
            gpos = gate.get_positions()
            print(f"  当前持仓          = {len(gpos)} 笔")
            for p in gpos:
                print(f"    {p.contract} size={p.size} entry={p.entry_price} "
                      f"upnl={p.unrealized_pnl:.4f} margin={p.margin:.2f} lev={p.leverage}x")
        except GateError as e:
            print("  ✗ 账户查询失败:", e)
            ok = False
    else:
        print("  ⚠ 未配置 API 凭证，跳过账户/持仓查询")

    # ---------------- 实时基差 ----------------
    line()
    print(f"【实时基差】采样 {args.samples} 次，间隔 {args.interval}s")
    samples = []
    for i in range(args.samples):
        tick = mt5.tick()
        if tick is None:
            break
        try:
            s = gate.get_contract()
            ob = gate.get_order_book(limit=5)
        except GateError:
            break
        mid = (tick.bid + tick.ask) / 2
        sig = s.mark_price - mid
        exec_ = float(ob["bids"][0]["p"]) - tick.ask
        samples.append((sig, exec_, mid, s.mark_price))
        if i < 3 or i == args.samples - 1:
            print(f"  [{i+1}] mt5_mid={mid:.2f} gate_mark={s.mark_price:.2f} "
                  f"S_signal={sig:+.3f} S_exec={exec_:+.3f}")
        time.sleep(args.interval)

    if samples:
        sigs = [x[0] for x in samples]
        line()
        print(f"  S_signal: mean={statistics.mean(sigs):+.3f} std={statistics.pstdev(sigs):.3f} "
              f"min={min(sigs):+.3f} max={max(sigs):+.3f} USD/OZ")
        print(f"  当前基差 = {statistics.mean(sigs):+.3f} USD/OZ "
              f"({statistics.mean(sigs)/samples[-1][2]*100:+.4f}%)")
        print()
        print("  文档 §3.7 参考值：mean=+6.42, std=0.185, 约 +0.155%")
        print("  若偏离此区间 -> broker 偏移或市场状态变化，需重新标定 MA 窗口")
    else:
        print("  未能采样")

    # ---------------- 资金费率 ----------------
    line()
    print("【资金费率】最近 30 期")
    try:
        hist = gate.funding_rate_latest()[-30:]
        nz = [r for _, r in hist if r != 0]
        print(f"  非零 {len(nz)}/{len(hist)}，累计 {sum(r for _,r in hist)*100:+.4f}%")
        for ts, r in hist[-6:]:
            print(f"    {time.strftime('%Y-%m-%d %H:%M', time.gmtime(ts))} UTC  {r*100:+.4f}%")
    except GateError as e:
        print("  ✗ 拉取失败:", e)

    line()
    print("探测完成。" + ("" if ok else " 部分检查失败，请先解决上述 ✗ 项。"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
