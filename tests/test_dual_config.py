"""双 MT5 配置与 worker 通信协议的测试。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from hedge.adapters.mt5_worker import Worker
from hedge.config import load_config

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(body, encoding="utf-8")
    return p


def _secrets(tmp_path: Path, body: str = "") -> Path:
    p = tmp_path / "secrets.env"
    p.write_text(body, encoding="utf-8")
    return p


_DUAL_YAML = """
mode: paper
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "D:/mt5_gc/terminal64.exe"
    symbol: "gc"
  long_leg:
    terminal_path: "D:/mt5_xau/terminal64.exe"
    symbol: "xauusd"
"""


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def test_dual_mode_requires_two_terminal_paths(tmp_path):
    p = _write(tmp_path, """
mode: paper
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "D:/a/terminal64.exe"
    symbol: "GC"
  long_leg:
    symbol: "XAUUSD"
""")
    with pytest.raises(ValueError, match="long_leg.terminal_path"):
        load_config(p, _secrets(tmp_path))


def test_leg_requires_symbol(tmp_path):
    p = _write(tmp_path, """
mode: paper
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "D:/a/terminal64.exe"
  long_leg:
    terminal_path: "D:/b/terminal64.exe"
    symbol: "XAUUSD"
""")
    with pytest.raises(ValueError, match="symbol"):
        load_config(p, _secrets(tmp_path))


def test_dual_mode_rejects_same_symbol(tmp_path):
    p = _write(tmp_path, """
mode: paper
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "D:/a/terminal64.exe"
    symbol: "XAUUSD"
  long_leg:
    terminal_path: "D:/b/terminal64.exe"
    symbol: "XAUUSD"
""")
    with pytest.raises(ValueError, match="symbol 不能相同"):
        load_config(p, _secrets(tmp_path))


def test_dual_mode_symbols_uppercased(tmp_path):
    cfg = load_config(_write(tmp_path, _DUAL_YAML), _secrets(tmp_path))
    assert cfg.legs.short_leg.symbol == "GC"
    assert cfg.legs.long_leg.symbol == "XAUUSD"
    assert cfg.legs.is_dual


def test_gate_mode_is_default_and_backward_compatible(tmp_path):
    p = _write(tmp_path, "mode: paper\nmt5:\n  terminal_path: 'x'\n")
    cfg = load_config(p, _secrets(tmp_path))
    assert cfg.legs.mode == "gate_mt5"
    assert not cfg.legs.is_dual


def test_dual_mode_live_does_not_require_gate_credentials(tmp_path):
    p = _write(tmp_path, _DUAL_YAML)
    cfg = load_config(p, _secrets(tmp_path), mode_override="live")
    assert cfg.is_live
    assert not cfg.gate.has_credentials   # 双 MT5 不需要 Gate 凭证


def test_dual_leg_secrets_loaded(tmp_path):
    p = _write(tmp_path, _DUAL_YAML)
    sec = _secrets(tmp_path, "SHORT_LEG_LOGIN=111\nLONG_LEG_LOGIN=222\n")
    cfg = load_config(p, sec)
    assert cfg.legs.short_leg.login == 111
    assert cfg.legs.long_leg.login == 222


def test_invalid_legs_mode_rejected(tmp_path):
    p = _write(tmp_path, """
mode: paper
legs:
  mode: "bogus"
""")
    with pytest.raises(ValueError, match="legs.mode"):
        load_config(p, _secrets(tmp_path))


def test_dual_sizing_extra_fields(tmp_path):
    p = _write(tmp_path, """
mode: paper
legs:
  mode: "dual_mt5"
  short_leg:
    terminal_path: "D:/a/terminal64.exe"
    symbol: "GC"
  long_leg:
    terminal_path: "D:/b/terminal64.exe"
    symbol: "XAUUSD"
sizing:
  leg_margin_util: 0.4
  dual_cap_ratio: 0.8
""")
    cfg = load_config(p, _secrets(tmp_path))
    assert cfg.sizing.leg_margin_util == 0.4
    assert cfg.sizing.dual_cap_ratio == 0.8


# --------------------------------------------------------------------------
# worker 协议
# --------------------------------------------------------------------------

def test_worker_unknown_op_returns_error():
    w = Worker({"symbol": "GC", "magic": 1})
    res = w.dispatch("no_such_op", {})
    assert not res["ok"]
    assert "未知操作" in res["error"]


def test_worker_dispatch_does_not_raise():
    """单个命令异常不能拖垮 worker。"""
    w = Worker({"symbol": "GC", "magic": 1})
    # 未连接时调用 tick，应返回错误而不是抛异常
    res = w.dispatch("tick", {})
    assert not res["ok"]
    assert "error" in res


def test_worker_normalizes_symbol():
    w = Worker({"symbol": "gc", "magic": 1})
    assert w.symbol == "GC"


def test_worker_ops_table_covers_all_public_ops():
    w = Worker({"symbol": "GC", "magic": 1})
    for op in (
        "connect", "disconnect", "spec", "tick", "account",
        "positions", "orders", "order_send", "close_position", "deals", "symbols",
    ):
        assert op in Worker.OPS
        assert hasattr(w, Worker.OPS[op])


def test_worker_env_cfg_roundtrip():
    """worker 的配置来源是环境变量 JSON，必须能正确序列化。"""
    cfg = {
        "terminal_path": "D:/a/terminal64.exe",
        "symbol": "GC",
        "login": 123,
        "password": "p",
        "server": "s",
        "timeout_ms": 60000,
        "magic": 20261110,
        "portable": True,
    }
    raw = json.dumps(cfg, ensure_ascii=False)
    assert json.loads(raw)["symbol"] == "GC"
    assert json.loads(raw)["portable"] is True
