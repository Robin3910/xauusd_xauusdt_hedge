"""配置加载与校验测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from hedge.config import load_config


@pytest.fixture
def cfg_path(tmp_path: Path) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(
        """
mode: paper
mt5:
  terminal_path: "D:/tmgm/terminal64.exe"
  symbol: "xauusd"
gate:
  contract: "XAU_USDT"
sizing:
  gate_leverage: 2
signal:
  window_bars: 200
  k_z: 2.0
""",
        encoding="utf-8",
    )
    return p


def _secrets(tmp_path: Path, body: str = "") -> Path:
    p = tmp_path / "secrets.env"
    p.write_text(body, encoding="utf-8")
    return p


def test_loads_and_normalizes_symbol(cfg_path, tmp_path):
    cfg = load_config(cfg_path, _secrets(tmp_path))
    assert cfg.mt5.symbol == "XAUUSD"
    assert cfg.mode == "paper"
    assert cfg.signal.k_z == 2.0
    assert cfg.sizing.gate_leverage == 2


def test_live_requires_gate_credentials(cfg_path, tmp_path):
    with pytest.raises(ValueError, match="Gate API"):
        load_config(cfg_path, _secrets(tmp_path), mode_override="live")


def test_live_with_credentials_ok(cfg_path, tmp_path):
    sec = _secrets(tmp_path, "GATE_API_KEY=k\nGATE_API_SECRET=s\n")
    cfg = load_config(cfg_path, sec, mode_override="live")
    assert cfg.gate.has_credentials
    assert cfg.is_live


def test_allows_high_leverage_with_warning(cfg_path, tmp_path):
    # 高杠杆允许配置（全仓模式），实际杠杆由 hard_cap/权益 决定
    p = tmp_path / "c2.yaml"
    text = cfg_path.read_text(encoding="utf-8").replace("gate_leverage: 2", "gate_leverage: 100")
    p.write_text(text, encoding="utf-8")
    cfg = load_config(p, _secrets(tmp_path))
    assert cfg.sizing.gate_leverage == 100.0


def test_rejects_negative_leverage(cfg_path, tmp_path):
    p = tmp_path / "c2b.yaml"
    text = cfg_path.read_text(encoding="utf-8").replace("gate_leverage: 2", "gate_leverage: 0")
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="gate_leverage"):
        load_config(p, _secrets(tmp_path))


def test_rejects_small_window(cfg_path, tmp_path):
    p = tmp_path / "c3.yaml"
    text = cfg_path.read_text(encoding="utf-8").replace("window_bars: 200", "window_bars: 5")
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="window_bars"):
        load_config(p, _secrets(tmp_path))


def test_rejects_invalid_mode(cfg_path, tmp_path):
    with pytest.raises(ValueError):
        load_config(cfg_path, _secrets(tmp_path), mode_override="livex")


def test_secrets_override_yaml(tmp_path):
    p = tmp_path / "c4.yaml"
    p.write_text(
        "mode: paper\nmt5:\n  terminal_path: 'x'\n  login: 111\ngate:\n  contract: XAU_USDT\n",
        encoding="utf-8",
    )
    sec = _secrets(tmp_path, "MT5_LOGIN=999\n")
    cfg = load_config(p, sec)
    assert cfg.mt5.login == 999
