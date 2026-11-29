"""探测两个 MT5 终端里的黄金品种代码（GC / XAUUSD）。

用途：MT5 的 symbol 大小写敏感且带 broker 后缀，必须在真实终端里查。

用法：
    python scripts/probe_symbols.py
    python scripts/probe_symbols.py --config config/config.yaml
    python scripts/probe_symbols.py --leg short        # 只探空腿
    python scripts/probe_symbols.py --grep GC          # 只看包含 GC 的

输出：每个终端列出所有含黄金关键字的品种及其完整规格，
      并给出推荐填进 config 的 symbol 值。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from hedge.adapters.remote_mt5 import RemoteMt5Client  # noqa: E402
from hedge.config import load_config  # noqa: E402

# 黄金相关的品种关键字（不区分大小写）
GOLD_KEYS = ("GC", "GOLD", "XAU", "SILVER", "AG", "PLATINUM", "PA", "PALLADIUM")
# 期货/远期合约常见后缀
CME_SUFFIXES = ("1!", "2!", "3!", "4!", "5!", "6!", "7!", "8!", "9!", "12!", "Z6", "Z12", "M6", "U6")


def is_gold_like(name: str, desc: str) -> bool:
    """判断品种是否与黄金相关。"""
    text = f"{name} {desc}".upper()
    return any(k in text for k in GOLD_KEYS)


def is_future_contract(name: str) -> bool:
    """是否是期货合约（带数字后缀）而非现货。"""
    return any(name.upper().endswith(s) for s in CME_SUFFIXES)


def probe(client: RemoteMt5Client, label: str, grep: str = "") -> list[dict]:
    print("=" * 78)
    print(f"【{label}】终端: {client.cfg.terminal_path}")
    print("=" * 78)

    if not client.connect():
        print(f"  ✗ 连接失败: {client.last_error}")
        return []

    acct = client.account()
    if acct:
        print(f"  账号    = {acct.login} @ {acct.server}")
        print(f"  余额/权益 = {acct.balance:.2f} / {acct.equity:.2f} {acct.currency}")
        print(f"  杠杆    = {acct.leverage}")

    symbols = client.list_symbols()
    if not symbols:
        print("  ✗ 读不到品种列表")
        return []

    total = len(symbols)
    print(f"  终端共 {total} 个品种")

    # 当前配置的 symbol 是否存在
    cur = str(client.cfg.symbol)
    hit = next((s for s in symbols if s["name"].upper() == cur.upper()), None)
    if hit:
        print(f"\n  ✓ 配置的 symbol '{cur}' 存在")
        _print_spec(hit)
    else:
        print(f"\n  ✗ 配置的 symbol '{cur}' 不存在于该终端")

    if grep:
        matched = [s for s in symbols if grep.upper() in s["name"].upper()]
        print(f"\n  含 '{grep}' 的品种：{len(matched)} 个")
        for s in matched:
            _print_spec(s)
        return matched

    gold = [s for s in symbols if is_gold_like(s["name"], s.get("description", ""))]
    print(f"\n  黄金相关品种：{len(gold)} 个")
    for s in gold:
        _print_spec(s)

    # 推荐
    futures = [s for s in gold if is_future_contract(s["name"])]
    spots = [s for s in gold if not is_future_contract(s["name"])]
    print("\n  --- 建议 ---")
    if futures:
        print(f"  空腿（GC，做空用）推荐期货合约：")
        for s in futures[:8]:
            print(f"    {s['name']}  1手={s['trade_contract_size']}  最小{s['volume_min']}手 "
                  f"步进{s['volume_step']}  点差{s['spread']}")
        print(f"    → 填入 config: legs.short_leg.symbol: \"{futures[0]['name']}\"")
    else:
        print("  ⚠ 该终端没有带期货后缀的 GC 合约（可能是现货黄金或 CFD）")
        if gold:
            print(f"    可选：{gold[0]['name']}")
    if spots:
        print(f"  多腿（XAUUSD）现货候选：")
        for s in spots[:8]:
            print(f"    {s['name']}  1手={s['trade_contract_size']}  最小{s['volume_min']}手 "
                  f"步进{s['volume_step']}  点差{s['spread']}")

    return gold


def _print_spec(s: dict) -> None:
    print(
        f"    {s['name']:<14} 描述={s.get('description', '')[:28]:<30} "
        f"1手={s['trade_contract_size']:<10} 最小={s['volume_min']:<8} "
        f"步进={s['volume_step']:<8} 点差={s['spread']} digits={s['digits']}"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--secrets", default="config/secrets.env")
    ap.add_argument("--leg", choices=["short", "long", "both"], default="both",
                    help="要探测哪条腿")
    ap.add_argument("--grep", default="", help="只列出名称包含该关键字的品种")
    args = ap.parse_args()

    cfg = load_config(args.config, args.secrets)

    short_client = RemoteMt5Client(cfg.legs.short_leg, name="空腿")
    long_client = RemoteMt5Client(cfg.legs.long_leg, name="多腿")

    try:
        if args.leg in ("short", "both"):
            probe(short_client, f"空腿 / GC（{cfg.legs.short_leg.symbol}）", args.grep)
        if args.leg in ("long", "both"):
            probe(long_client, f"多腿 / XAUUSD（{cfg.legs.long_leg.symbol}）", args.grep)
    finally:
        short_client.stop()
        long_client.stop()

    print("\n探测完成。把上面「建议」里的 symbol 填进 config/config.yaml 的 legs 段。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
