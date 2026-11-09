"""实盘最小闭环测试：1 盎司开仓 -> 确认 -> 平仓。

这是上实盘前必须跑通的全链路验证：
  1. Gate 挂限价空单（maker）并确认成交
  2. MT5 下多单对冲并确认成交
  3. 校验两边仓位一致（1 盎司）
  4. 平掉 Gate 空头腿 -> 校验
  5. 平掉 MT5 多头腿 -> 校验
  6. 校验两边都归零

⚠️ 这是真实下单，会占用真实资金（1 盎司 ≈ 4121 USD 名义）。
   请先用 --dry-run 确认参数无误。

用法：
    python scripts/live_roundtrip.py --dry-run          # 只打印计划，不下单
    python scripts/live_roundtrip.py --oz 1            # 真实执行 1 盎司
    python scripts/live_roundtrip.py --oz 1 --keep-open # 测完不平仓
"""
from __future__ import annotations

import argparse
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

from hedge.adapters.gate_adapter import GateAdapter, GateError  # noqa: E402
from hedge.adapters.mt5_adapter import Mt5Adapter  # noqa: E402
from hedge.clock import FundingGuard, FundingSchedule, now_ts  # noqa: E402
from hedge.config import load_config  # noqa: E402
from hedge.monitor import Notifier  # noqa: E402
from hedge.storage import Storage  # noqa: E402

step = 0


def head(msg: str) -> None:
    global step
    step += 1
    print(f"\n[{step}] {msg}")
    print("-" * 62)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--secrets", default="config/secrets.env")
    ap.add_argument("--oz", type=float, default=1.0, help="测试盎司数")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不下单")
    ap.add_argument("--keep-open", action="store_true", help="测完不平仓")
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    args = ap.parse_args()

    cfg = load_config(args.config, args.secrets)
    print("=" * 62)
    print(f"实盘闭环测试  mode={cfg.mode}  oz={args.oz}")
    print("=" * 62)

    if not cfg.gate.has_credentials:
        print("✗ 未配置 Gate API 凭证，无法测试")
        return 1

    # ---- 连接 ----
    head("连接 MT5 与 Gate")
    mt5 = Mt5Adapter(cfg.mt5)
    if not mt5.connect():
        print("✗ MT5 连接失败")
        return 1
    spec = mt5.load_spec()
    if spec is None:
        print("✗ MT5 规格读取失败")
        return 1
    gate = GateAdapter(cfg.gate)
    try:
        gspec = gate.get_contract()
        gacct = gate.get_account()
    except GateError as e:
        print(f"✗ Gate 连接失败: {e}")
        return 1
    macct = mt5.account()
    print(f"  MT5 {spec.symbol} 1手={spec.trade_contract_size}盎司 min={spec.min_oz}盎司")
    print(f"  Gate {gspec.name} 1张={gspec.quanto_multiplier}盎司 maker={gspec.maker_fee_rate*100:+.5f}%")
    print(f"  Gate equity={gacct.equity:.2f} available={gacct.available:.2f}")
    print(f"  MT5 equity={macct.equity:.2f} free={macct.margin_free:.2f}")

    # ---- 换算 ----
    head("换算下单量")
    contracts = int(args.oz / gspec.quanto_multiplier)
    lots = round(args.oz / spec.trade_contract_size, 8)
    notional = args.oz * gspec.mark_price
    print(f"  目标: {args.oz} 盎司")
    print(f"  Gate: {contracts} 张 (必须整数)")
    print(f"  MT5:  {lots} 手")
    print(f"  名义: {notional:.2f} USD")
    print(f"  Gate 保证金需求: {gacct.total * 0.5 * 0.7 / max(cfg.sizing.gate_leverage,1):.2f} USD (估)")

    if contracts <= 0 or lots <= 0:
        print("✗ 换算结果为 0")
        return 1

    # ---- 费率节点 ----
    head("检查费率节点")
    sched = FundingSchedule(
        interval_seconds=gspec.funding_interval,
        offset_seconds=gspec.funding_offset,
        next_apply_ts=gspec.funding_next_apply,
    )
    guard = FundingGuard(sched, cfg.funding.buffer_s, cfg.funding.post_settlement_delay_s)
    print(f"  {guard.describe()}")
    if guard.is_blocked():
        print("✗ 当前在费率节点危险窗口，请稍后重试")
        return 1

    # ---- 初始持仓 ----
    head("检查初始持仓")
    gpos = gate.get_positions()
    mpos = mt5.positions()
    print(f"  Gate 持仓 {len(gpos)} 笔, MT5 持仓 {len(mpos)} 笔")
    if any(p.size < 0 for p in gpos) or any(p.volume > 0 for p in mpos):
        print("✗ 当前已有持仓，请先清理干净再跑闭环测试")
        return 1

    if args.dry_run:
        head("DRY RUN 结束（未下单）")
        print("计划：")
        print(f"  1. Gate 挂限价空单 {contracts} 张")
        print(f"  2. MT5 下多单 {lots} 手")
        print(f"  3. 校验两边各 1 盎司")
        print(f"  4. Gate 平空 -> MT5 平多")
        print("\n去掉 --dry-run 执行真实下单。")
        return 0

    if not args.yes:
        ans = input(f"\n确认执行真实下单 {args.oz} 盎司（名义 {notional:.2f} USD）? 输入 yes 继续: ")
        if ans.strip().lower() != "yes":
            print("已取消")
            return 0

    notifier = Notifier(cfg)
    storage = Storage(cfg.abspath(cfg.runtime.db_path))
    run_id = f"roundtrip-{now_ts()}"

    # ---- 下 Gate 空单 ----
    head("Gate 挂限价空单")
    ob = gate.get_order_book(limit=5)
    limit_price = float(ob["bids"][0]["p"])
    print(f"  挂单价 {limit_price:.2f} (当前 bid {limit_price})")
    order = gate.place_limit_short(contracts, limit_price, tif="gtc", text="rt_test")
    print(f"  订单 id={order.id} status={order.status}")

    filled = False
    deadline = time.time() + cfg.execution.limit_ttl_s
    while time.time() < deadline:
        cur = gate.get_order(order.id)
        if cur is None:
            print("  查询订单失败")
            break
        if cur.is_filled:
            filled = True
            print(f"  ✓ 成交 @ {cur.price}")
            break
        if not cur.is_open:
            print(f"  订单状态 {cur.status}（未成交）")
            break
        time.sleep(1.0)

    if not filled:
        print("  撤单")
        gate.cancel_order(order.id)
        print("✗ Gate 空单未成交，测试终止（这是正常的：maker 挂单不保证成交）")
        return 1

    # ---- 下 MT5 多单 ----
    head("MT5 下多单对冲")
    tick = mt5.tick()
    ok, msg, rc = mt5.order_send(spec.symbol, "buy", lots, price=None, comment="rt_test")
    print(f"  下单结果 ok={ok} msg={msg} retcode={rc}")
    reached, net = mt5.wait_for_position(lots, timeout_s=10.0)
    print(f"  MT5 净手数 {net:.4f} (期望 {lots})")
    if not reached:
        print("✗ MT5 未确认成交")
        print("  → 立即回滚 Gate 空腿")
        try:
            gate.place_market_long(contracts, text="rollback")
            print("  回滚已发出")
        except GateError as e:
            print(f"  ✗ 回滚失败: {e}")
            notifier.critical("闭环测试回滚失败", f"MT5 未成交，Gate 回滚失败: {e}\n请立即人工处理！")
        return 1
    print("  ✓ MT5 对冲完成")

    # ---- 校验 ----
    head("校验两边仓位")
    gpos = gate.get_positions()
    mpos = mt5.positions()
    gate_oz = sum(abs(p.size) for p in gpos if p.size < 0) * gspec.quanto_multiplier
    mt5_oz = sum(p.volume for p in mpos if p.volume > 0) * spec.trade_contract_size
    print(f"  Gate 空头 {gate_oz:.4f} 盎司")
    print(f"  MT5 多头  {mt5_oz:.4f} 盎司")
    ok = abs(gate_oz - args.oz) < 0.01 and abs(mt5_oz - args.oz) < 0.01
    print(f"  {'✓' if ok else '✗'} 两腿是否等量: {ok}")

    if args.keep_open:
        head("完成（保留持仓）")
        print(f"  已开仓 {args.oz} 盎司对冲，run_id={run_id}")
        print("  手动平仓：Gate 平多 + MT5 平空")
        return 0

    # ---- 平仓 ----
    head("平仓：先 Gate 空腿")
    ob = gate.get_order_book(limit=5)
    close_price = float(ob["asks"][0]["p"])
    print(f"  挂平仓限价单（买入平空）{contracts} 张 @ {close_price:.2f}")
    try:
        close_order = gate.place_limit_long(contracts, close_price, tif="gtc", text="rt_close")
        print(f"  订单 id={close_order.id}")
        deadline = time.time() + cfg.execution.limit_ttl_s
        closed = False
        while time.time() < deadline:
            cur = gate.get_order(close_order.id)
            if cur and cur.is_filled:
                print(f"  ✓ Gate 平仓成交 @ {cur.price}")
                closed = True
                break
            if cur and not cur.is_open:
                break
            time.sleep(1.0)
        if not closed:
            print("  限价平仓未成交，撤单改市价")
            gate.cancel_order(close_order.id)
            gate.place_market_long(contracts, text="rt_close")
            print("  已发市价平仓")
    except GateError as e:
        print(f"  ✗ Gate 平仓失败: {e}")
        notifier.critical("闭环测试平仓失败", f"Gate 平空失败: {e}\n请立即人工处理！")

    time.sleep(2)

    head("平仓：MT5 多腿")
    for p in mt5.positions():
        if p.volume > 0:
            ok, msg = mt5.close_position(p.ticket)
            print(f"  平 ticket={p.ticket} {p.volume}手 -> ok={ok} {msg}")
    time.sleep(1)

    # ---- 最终校验 ----
    head("最终校验")
    gpos = gate.get_positions()
    mpos = mt5.positions()
    gate_oz = sum(abs(p.size) for p in gpos if p.size < 0) * gspec.quanto_multiplier
    mt5_oz = sum(p.volume for p in mpos if p.volume > 0) * spec.trade_contract_size
    print(f"  Gate 空头 {gate_oz:.4f} 盎司 (期望 0)")
    print(f"  MT5 多头  {mt5_oz:.4f} 盎司 (期望 0)")
    if gate_oz < 0.01 and mt5_oz < 0.01:
        print("  ✓ 两腿已归零，闭环测试通过")
    else:
        print("  ✗ 仍有残留持仓，请人工检查")
        notifier.critical("闭环测试后仍有残留", f"Gate {gate_oz:.4f}OZ / MT5 {mt5_oz:.4f}OZ")

    storage.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
