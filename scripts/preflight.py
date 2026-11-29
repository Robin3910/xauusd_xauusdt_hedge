"""实盘前最后检查：不下单，只验证所有依赖与状态。

用法：
    python scripts/preflight.py

检查项：
  1. 配置完整性（live 模式的必要项）
  2. MT5 连接 + 规格 + 免息校验
  3. Gate 连接 + 合约规格 + 账户 + 持仓
  4. 双边报价时间对齐 + 基差合理性
  5. 资金费率节点
  6. 资金费率历史拉取（分窗翻页）
  7. 企微 webhook
  8. 数据库可写
  9. kill switch 状态
"""
from __future__ import annotations

import argparse
import os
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

from hedge.adapters.gate_adapter import GateAdapter, GateError  # noqa: E402
from hedge.adapters.mt5_adapter import Mt5Adapter  # noqa: E402
from hedge.adapters.remote_mt5 import RemoteMt5Client  # noqa: E402
from hedge.clock import FundingGuard, FundingSchedule  # noqa: E402
from hedge.config import load_config  # noqa: E402

OK = "[OK]  "
BAD = "[FAIL]"
WARN = "[WARN]"

failures: list[str] = []
warnings: list[str] = []


def check(cond: bool, label: str, detail: str = "", fatal: bool = True) -> bool:
    global failures
    if cond:
        print(f"  {OK} {label}" + (f"  {detail}" if detail else ""))
        return True
    print(f"  {BAD} {label}" + (f"  {detail}" if detail else ""))
    if fatal:
        failures.append(label)
    else:
        warnings.append(label)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--secrets", default="config/secrets.env")
    ap.add_argument("--require-live", action="store_true", help="要求 live 模式配置完整")
    args = ap.parse_args()

    cfg = load_config(args.config, args.secrets)
    print("=" * 68)
    print(f"实盘前检查  mode={cfg.mode}  {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}")
    print("=" * 68)

    # 1. 配置
    print("\n[1] 配置")
    check(bool(cfg.mt5.terminal_path) or cfg.legs.is_dual, "MT5 终端路径已配置")
    if cfg.legs.is_dual:
        check(bool(cfg.legs.short_leg.terminal_path), "空腿(GC) 终端路径已配置",
              cfg.legs.short_leg.terminal_path)
        check(bool(cfg.legs.long_leg.terminal_path), "多腿(XAUUSD) 终端路径已配置",
              cfg.legs.long_leg.terminal_path)
        check(cfg.legs.short_leg.symbol != cfg.legs.long_leg.symbol,
              "两腿 symbol 不同",
              f"{cfg.legs.short_leg.symbol} / {cfg.legs.long_leg.symbol}")
        check(cfg.legs.short_leg.portable and cfg.legs.long_leg.portable,
              "两个终端都启用 portable 模式", "多终端共存必须为 true", fatal=False)
    check(cfg.gate.has_credentials or cfg.legs.is_dual, "Gate API 凭证已配置",
          fatal=(args.require_live or cfg.is_live))
    check(cfg.notify.wecom_webhook or not cfg.notify.enabled, "企微 webhook 已配置",
          fatal=False)
    check(not cfg.execution.allow_market_order,
          "未启用市价单（maker 返佣是策略成立前提）", fatal=False)
    check(cfg.sizing.gate_max_actual_leverage <= 25,
          f"实际杠杆上限 {cfg.sizing.gate_max_actual_leverage}x"
          f"（正常建议 ≤4x，小额实盘测试可放宽；大资金前务必调回）",
          fatal=False)
    check(cfg.signal.k_z >= 1.5, f"k_z={cfg.signal.k_z} >= 1.5")

    if cfg.legs.is_dual:
        return preflight_dual(cfg, args)
    return preflight_gate(cfg, args)


def preflight_dual(cfg, args) -> int:
    """双 MT5 方案（GC 空 + XAUUSD 多）的检查。"""
    # 2. 两个终端
    print("\n[2] 双 MT5 终端")
    short_client = RemoteMt5Client(cfg.legs.short_leg, name="空腿/GC")
    long_client = RemoteMt5Client(cfg.legs.long_leg, name="多腿/XAUUSD")

    short_spec = long_spec = None
    try:
        if not check(short_client.connect(), "空腿(GC) 连接成功"):
            return 1
        short_spec = short_client.load_spec()
        if not check(short_spec is not None, "空腿(GC) 合约规格可读"):
            return 1
        print(f"        1手={short_spec.trade_contract_size}盎司 "
              f"最小={short_spec.min_oz}盎司 点差={short_spec.spread}")
        s_acct = short_client.account()
        if check(s_acct is not None, "空腿(GC) 账户信息可读"):
            print(f"        账号 {s_acct.login} @ {s_acct.server}  "
                  f"equity={s_acct.equity:.2f} free={s_acct.margin_free:.2f} "
                  f"lev={s_acct.leverage}")
        matched, detail = short_client.check_swap_expectation()
        check(matched, "空腿(GC) 免息校验", detail, fatal=False)
        check(True, "空腿(GC) 当前持仓", f"{len(short_client.positions(short_spec.symbol))} 笔",
              fatal=False)

        if not check(long_client.connect(), "多腿(XAUUSD) 连接成功"):
            return 1
        long_spec = long_client.load_spec()
        if not check(long_spec is not None, "多腿(XAUUSD) 合约规格可读"):
            return 1
        print(f"        1手={long_spec.trade_contract_size}盎司 "
              f"最小={long_spec.min_oz}盎司 点差={long_spec.spread}")
        l_acct = long_client.account()
        if check(l_acct is not None, "多腿(XAUUSD) 账户信息可读"):
            print(f"        账号 {l_acct.login} @ {l_acct.server}  "
                  f"equity={l_acct.equity:.2f} free={l_acct.margin_free:.2f} "
                  f"lev={l_acct.leverage}")
        matched, detail = long_client.check_swap_expectation()
        check(matched, "多腿(XAUUSD) 免息校验", detail, fatal=False)
        check(True, "多腿(XAUUSD) 当前持仓",
              f"{len(long_client.positions(long_spec.symbol))} 笔", fatal=False)

        # 两个终端必须是不同账号
        if s_acct and l_acct:
            check(s_acct.login != l_acct.login, "两个终端是不同账号",
                  f"{s_acct.login} / {l_acct.login}")

        # 3. 两腿报价对齐
        print("\n[3] 两腿报价与价差")
        samples = []
        for _ in range(10):
            s_tick = short_client.tick()
            l_tick = long_client.tick()
            if s_tick is None or l_tick is None:
                break
            s_mid = (s_tick.bid + s_tick.ask) / 2
            l_mid = (l_tick.bid + l_tick.ask) / 2
            samples.append((s_mid - l_mid, s_mid, l_mid))
            time.sleep(1.5)

        if samples:
            sigs = [x[0] for x in samples]
            print(f"        价差 S_signal 均值 {sum(sigs)/len(sigs):+.3f} USD/OZ "
                  f"(GC_mid − XAUUSD_mid)")
            print(f"        GC_mid   ≈ {samples[-1][1]:.2f}")
            print(f"        XAUUSD_mid ≈ {samples[-1][2]:.2f}")
            check(True, "两腿报价可读", f"{len(samples)} 组样本")
        else:
            check(False, "能取到两腿报价")

        # 4. 两腿持仓对等性
        print("\n[4] 两腿持仓")
        s_oz = sum(
            p.volume * short_spec.trade_contract_size
            for p in short_client.positions(short_spec.symbol) if p.is_short
        )
        l_oz = sum(
            p.volume * long_spec.trade_contract_size
            for p in long_client.positions(long_spec.symbol) if p.is_long
        )
        print(f"        GC 空头 {s_oz:.2f} OZ / XAUUSD 多头 {l_oz:.2f} OZ")
        check(abs(s_oz - l_oz) < 1e-6 or (s_oz == 0 and l_oz == 0),
              "两腿持仓对等（无裸仓）", f"差 {s_oz - l_oz:+.2f} OZ", fatal=False)
    finally:
        short_client.stop()
        long_client.stop()

    # 5. 企微
    print("\n[5] 企业微信")
    if cfg.notify.wecom_webhook:
        from hedge.monitor import Notifier

        n = Notifier(cfg)
        check(n.test(), "webhook 可发送")
    else:
        print(f"  {WARN} 未配置 webhook（告警将只写日志）")

    # 6. 数据库
    print("\n[6] 存储")
    db_path = cfg.abspath(cfg.runtime.db_path)
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(db_path))
        c.execute("CREATE TABLE IF NOT EXISTS _preflight (id INTEGER)")
        c.execute("DROP TABLE _preflight")
        c.commit()
        c.close()
        check(True, "数据库可写", str(db_path))
    except Exception as e:
        check(False, "数据库可写", str(e))

    # 7. kill switch
    print("\n[7] 风控开关")
    ks = cfg.root / cfg.risk.kill_switch_file
    check(not ks.exists(), "kill switch 未启用", f"{ks.name} 不存在 = 可开仓")

    # 汇总
    print("\n" + "=" * 68)
    if failures:
        print(f"❌ {len(failures)} 项检查失败：")
        for f in failures:
            print(f"   - {f}")
    if warnings:
        print(f"⚠ {len(warnings)} 项警告：")
        for w in warnings:
            print(f"   - {w}")
    if not failures:
        print("✅ 全部关键检查通过")
        if cfg.mode != "live":
            print(f"   当前是 {cfg.mode} 模式。改 live 前请确认上面没有 WARN。")
    print("=" * 68)
    return 1 if failures else 0


def preflight_gate(cfg, args) -> int:
    """原方案（Gate × MT5）的检查。"""

    # 2. MT5
    print("\n[2] MT5")
    mt5 = Mt5Adapter(cfg.mt5)
    if not check(mt5.connect(), "MT5 连接成功"):
        print("\n无法连接 MT5，后续检查终止")
        return 1
    spec = mt5.load_spec()
    if not check(spec is not None, "MT5 合约规格可读"):
        return 1
    check(spec.trade_contract_size > 0, "trade_contract_size 有效",
          f"1手={spec.trade_contract_size}盎司")
    check(spec.min_oz <= 1.0 + 1e-9, "最小可对冲粒度 <= 1 盎司", f"{spec.min_oz} 盎司")
    acct = mt5.account()
    if check(acct is not None, "MT5 账户信息可读"):
        print(f"        账号 {acct.login} @ {acct.server}  "
              f"equity={acct.equity:.2f} free={acct.margin_free:.2f} lev={acct.leverage}")
    matched, detail = mt5.check_swap_expectation()
    check(matched, "免息校验", detail, fatal=False)
    n_pos = len(mt5.positions())
    check(True, "MT5 当前持仓", f"{n_pos} 笔", fatal=False)

    # 3. Gate
    print("\n[3] Gate")
    gate = GateAdapter(cfg.gate)
    try:
        gspec = gate.get_contract()
        check(True, "Gate 合约信息可读", gspec.name)
        check(gspec.quanto_multiplier > 0, "quanto_multiplier 有效",
              f"1张={gspec.quanto_multiplier}盎司")
        check(gspec.maker_fee_rate < 0, "maker 费率为负（返佣）",
              f"{gspec.maker_fee_rate*100:+.5f}%")
        check(gspec.funding_interval == 14400, "资金费率间隔 4 小时",
              f"{gspec.funding_interval}s")
    except GateError as e:
        check(False, "Gate 合约信息可读", str(e))
        gspec = None

    if cfg.gate.has_credentials:
        try:
            gacct = gate.get_account()
            check(True, "Gate 账户可读",
                  f"equity={gacct.equity:.2f} available={gacct.available:.2f} {gacct.currency}")
            gpos = gate.get_positions()
            check(True, "Gate 持仓可读",
                  f"{len(gpos)} 笔" + (f" | {gpos[0].contract} size={gpos[0].size}" if gpos else ""),
                  fatal=False)
            if not any(p.size < 0 for p in gpos):
                check(True, "当前无 Gate 空头持仓（可从零开始建仓）", fatal=False)
            else:
                check(True, "已有 Gate 空头持仓（启动时需核对对账）", fatal=False)
        except GateError as e:
            check(False, "Gate 账户可读", str(e))
    else:
        print(f"  {WARN} 未配置 Gate 凭证，跳过账户检查")

    # 4. 报价对齐
    print("\n[4] 双边报价与基差")
    if gspec is not None:
        samples = []
        for _ in range(10):
            tick, utc_ts = mt5.tick_utc()
            try:
                s = gate.get_contract()
                ob = gate.get_order_book(limit=5)
            except GateError:
                break
            if tick is None:
                break
            mid = (tick.bid + tick.ask) / 2
            sig = s.mark_price - mid
            ex = float(ob["bids"][0]["p"]) - tick.ask
            samples.append((sig, ex, utc_ts, int(time.time())))
            time.sleep(1.5)

        if samples:
            skews = [g - m for _, _, m, g in samples]
            sigs = [s[0] for s in samples]
            check(max(abs(x) for x in skews) <= 5,
                  "双边报价时间已对齐",
                  f"最大偏差 {max(abs(x) for x in skews):.2f}s（服务器偏移 {mt5.clock.offset:.0f}s 已补偿）")
            check(min(sigs) > 0 and max(sigs) < 30,
                  "基差在合理区间",
                  f"{min(sigs):+.2f} ~ {max(sigs):+.2f} USD/OZ（文档参考 +5~+8）")
        else:
            check(False, "能取到双边报价")

    # 5. 费率节点
    print("\n[5] 资金费率节点")
    if gspec is not None:
        sched = FundingSchedule(
            interval_seconds=gspec.funding_interval,
            offset_seconds=gspec.funding_offset,
            next_apply_ts=gspec.funding_next_apply,
        )
        guard = FundingGuard(sched, cfg.funding.buffer_s, cfg.funding.post_settlement_delay_s)
        nodes = sched.nodes(count=6, now=int(time.time()))
        for n in nodes[-4:]:
            print(f"        节点 {time.strftime('%Y-%m-%d %H:%M', time.gmtime(n))} UTC")
        check(not guard.is_blocked(), "当前不在费率节点危险窗口", guard.describe())

    # 6. 费率历史
    print("\n[6] 资金费率历史（分窗翻页）")
    try:
        hist = gate.funding_rate_paged(int(time.time()) - 30 * 86400, int(time.time()))
        check(len(hist) > 100, "30 天费率历史可拉取", f"{len(hist)} 条")
        if hist:
            tot = sum(r for _, r in hist)
            check(True, "近 30 天累计费率", f"{tot*100:+.4f}%")
    except GateError as e:
        check(False, "资金费率历史可拉取", str(e), fatal=False)

    # 7. 企微
    print("\n[7] 企业微信")
    if cfg.notify.wecom_webhook:
        from hedge.monitor import Notifier

        n = Notifier(cfg)
        ok = n.test()
        check(ok, "webhook 可发送")
    else:
        print(f"  {WARN} 未配置 webhook（告警将只写日志）")

    # 8. 数据库
    print("\n[8] 存储")
    db_path = cfg.abspath(cfg.runtime.db_path)
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(db_path))
        c.execute("CREATE TABLE IF NOT EXISTS _preflight (id INTEGER)")
        c.execute("DROP TABLE _preflight")
        c.commit()
        c.close()
        check(True, "数据库可写", str(db_path))
    except Exception as e:
        check(False, "数据库可写", str(e))

    # 9. kill switch
    print("\n[9] 风控开关")
    ks = cfg.root / cfg.risk.kill_switch_file
    check(not ks.exists(), "kill switch 未启用", f"{ks.name} 不存在 = 可开仓")

    # 汇总
    print("\n" + "=" * 68)
    if failures:
        print(f"❌ {len(failures)} 项检查失败：")
        for f in failures:
            print(f"   - {f}")
    if warnings:
        print(f"⚠ {len(warnings)} 项警告：")
        for w in warnings:
            print(f"   - {w}")
    if not failures:
        print("✅ 全部关键检查通过")
        if cfg.mode != "live":
            print(f"   当前是 {cfg.mode} 模式。改 live 前请确认上面没有 WARN。")
    print("=" * 68)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
