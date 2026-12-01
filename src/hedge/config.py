"""配置模型：加载 config.yaml + secrets.env，做启动前校验。

设计要点：
- 全部时间处理显式带 UTC 时区
- 启动即校验关键参数，避免带着错误配置上实盘
- secrets 优先级高于 yaml（yaml 里不写真实密钥）
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "config.yaml"
DEFAULT_SECRETS = ROOT / "config" / "secrets.env"


class MT5Config(BaseModel):
    terminal_path: str = ""
    symbol: str = "XAUUSD"
    login: int | None = None
    password: str | None = None
    server: str | None = None
    timeout_ms: int = 60_000
    magic: int = 20261109
    expect_swap_long: float = 0.0
    swap_tolerance: float = 0.001

    @field_validator("symbol")
    @classmethod
    def _upper(cls, v: str) -> str:
        # MT5 symbol 大小写敏感，统一大写（实测小写 xauusd 返回 None）
        return v.upper()


class LegConfig(BaseModel):
    """单条 MT5 腿的配置（一个终端 + 一个品种 + 一个账号）。

    双 MT5 方案里两条腿各占一个终端：short_leg 做空（GC），
    long_leg 做多（XAUUSD）。
    """

    name: str = "leg"
    terminal_path: str = ""
    symbol: str = ""
    login: int | None = None
    password: str | None = None
    server: str | None = None
    timeout_ms: int = 60_000
    magic: int = 20261109
    # portable=True 时终端以便携模式启动（多终端共存时必须为 True）
    portable: bool = False
    expect_swap_long: float = 0.0
    swap_tolerance: float = 0.001

    @field_validator("symbol")
    @classmethod
    def _upper(cls, v: str) -> str:
        # MT5 symbol 大小写敏感，统一大写（实测小写 xauusd 返回 None）
        return v.upper()

    @model_validator(mode="after")
    def _check(self) -> "LegConfig":
        if not self.symbol:
            raise ValueError("symbol 不能为空（MT5 品种名大小写敏感）")
        return self


class LegsConfig(BaseModel):
    """双腿配置。mode 决定走哪条腿组合方案。

    - dual_mt5 : 两个 MT5 终端对冲（GC 空 + XAUUSD 多），不再使用 Gate
    - gate_mt5 : 原方案（Gate 永续空 + MT5 XAUUSD 多）
    """

    # 默认走原方案（gate_mt5），保持向后兼容；
    # 要用双 MT5 方案需在 config 里显式设置 legs.mode = dual_mt5
    mode: str = "gate_mt5"
    # 做空的腿（GC）
    short_leg: LegConfig = Field(
        default_factory=lambda: LegConfig(name="gc", symbol="GC", magic=20261110)
    )
    # 做多的腿（XAUUSD）
    long_leg: LegConfig = Field(
        default_factory=lambda: LegConfig(name="xauusd", symbol="XAUUSD", magic=20261109)
    )
    # 两腿报价对齐容差（秒）：超过则视为报价不一致，冻结开仓
    quote_align_tolerance_s: float = 3.0

    @model_validator(mode="after")
    def _check(self) -> "LegsConfig":
        if self.mode not in ("dual_mt5", "gate_mt5"):
            raise ValueError("legs.mode 只能是 dual_mt5/gate_mt5")
        if self.mode == "dual_mt5":
            if not self.short_leg.terminal_path:
                raise ValueError(
                    "legs.short_leg.terminal_path 未配置（双 MT5 方案需要两个终端路径）"
                )
            if not self.long_leg.terminal_path:
                raise ValueError(
                    "legs.long_leg.terminal_path 未配置（双 MT5 方案需要两个终端路径）"
                )
            if self.short_leg.symbol == self.long_leg.symbol:
                raise ValueError("两条腿的 symbol 不能相同")
        return self

    @property
    def is_dual(self) -> bool:
        return self.mode == "dual_mt5"


class GateConfig(BaseModel):
    settle: str = "usdt"
    contract: str = "XAU_USDT"
    base_url: str = "https://api.gateio.ws/api/v4"
    api_key: str = ""
    api_secret: str = ""
    timeout_s: float = 15.0
    recv_window: int = 5
    max_retries: int = 3
    retry_backoff_s: float = 0.8
    # 保证金模式：cross（全仓，leverage=0 + cross_leverage_limit）| isolated（逐仓）
    margin_mode: str = "cross"
    # 手续费返佣比例（0~1）：对已支付的手续费（taker）返还的比例。
    # has_maker_rebate=false 时 maker 费率按 0 计（无 maker 返佣）
    fee_rebate_ratio: float = 0.0
    has_maker_rebate: bool = False

    @field_validator("margin_mode")
    @classmethod
    def _check_mode(cls, v: str) -> str:
        if v not in ("cross", "isolated"):
            raise ValueError("gate.margin_mode 只能是 cross/isolated")
        return v

    @field_validator("fee_rebate_ratio")
    @classmethod
    def _check_rebate(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("gate.fee_rebate_ratio 必须在 0~1 之间")
        return v

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)


class SizingConfig(BaseModel):
    hard_cap_notional_usd: float = 20_000
    min_oz: float = 1.0
    max_tranches: int = 5
    gate_equity_util: float = 0.5
    gate_leverage: float = 2.0
    # 实际杠杆上限：Gate 名义仓位 / Gate 权益 不得超过此值。
    # 高杠杆（100x）模式下这是真正的安全边界（决定爆仓距离）
    gate_max_actual_leverage: float = 4.0
    mt5_margin_util: float = 0.5
    margin_buffer: float = 0.3
    # --- 双 MT5 方案（dual_mt5）专用 ---
    # 每条腿的 MT5 free margin 利用率（两条腿各自独立计算）
    leg_margin_util: float = 0.5
    # 双腿名义不允许超过的比例（相对 hard_cap），留出安全余量
    dual_cap_ratio: float = 1.0


class SignalConfig(BaseModel):
    window_bars: int = 200
    bar_seconds: int = 900
    k_z: float = 2.0
    k_dev: float = 0.0
    s_exec_min: float = 0.0
    allow_short_only: bool = True
    # 指标预热：启动时用历史基差 bar 灌满滚动窗口（空字符串 = 不预热）
    seed_path: str = "data/basis_15m_clean.json"

    @model_validator(mode="after")
    def _check(self) -> "SignalConfig":
        if self.window_bars < 20:
            raise ValueError("signal.window_bars 至少 20，否则 MA 噪声过大")
        if self.k_z <= 0:
            raise ValueError("signal.k_z 必须为正")
        return self


class ExitConfig(BaseModel):
    take_profit_usd: float = 0.0
    take_profit_z: float = 0.5
    min_net_profit_usd: float = 0.5


class FundingConfig(BaseModel):
    buffer_s: int = 120
    on_negative: str = "none"
    negative_streak_alert: int = 3
    post_settlement_delay_s: int = 30

    @field_validator("on_negative")
    @classmethod
    def _check(cls, v: str) -> str:
        if v not in ("none", "reduce", "close"):
            raise ValueError("funding.on_negative 只能是 none/reduce/close")
        return v


class ExecutionConfig(BaseModel):
    limit_ttl_s: int = 60
    tranche_interval_s: int = 60
    entry_offset_ticks: int = 0
    exit_offset_ticks: int = 1
    allow_market_order: bool = False
    max_chase_ticks: int = 5
    max_leg_exposure_ratio: float = 0.05
    # 双 MT5 入场方式：market = 信号触发即市价成交（吃点差但确定性高）
    # limit = 限价挂单 maker 成交（可能挂不上/被 10015 拒，快行情下失败率高）
    entry_style: str = "limit"


class RiskConfig(BaseModel):
    max_daily_entries: int = 5
    stale_tick_s: float = 5.0
    maintenance_margin_mult: float = 1.5
    mt5_free_margin_buffer: float = 0.3
    kill_switch_file: str = "STOP"


class ReconConfig(BaseModel):
    # live 模式下检测到本地无记录的系统挂单（text 以 t- 开头）时自动撤单
    auto_cancel_orphan_orders: bool = True


class RuntimeConfig(BaseModel):
    loop_interval_s: float = 1.0
    mt5_poll_s: float = 1.0
    gate_poll_s: float = 1.0
    funding_poll_s: float = 60.0
    recon_interval_s: float = 30.0
    quote_align_tolerance_s: float = 2.0
    db_path: str = "data/state.db"
    spread_path: str = "data/spread_1m.parquet"
    log_dir: str = "logs"
    log_level: str = "INFO"


class NotifyConfig(BaseModel):
    wecom_webhook: str = ""
    enabled: bool = True
    dedup_s: int = 300
    daily_report_hhmm: str = "09:00"


class PaperConfig(BaseModel):
    # paper 模式 mock 资金（0 = 使用真实账户数据），用于在无资金时走通仓位计算链路
    mock_gate_equity_usdt: float = 0.0
    mock_mt5_free_margin_usd: float = 0.0


class AppConfig(BaseModel):
    mode: str = "paper"
    mt5: MT5Config = Field(default_factory=MT5Config)
    gate: GateConfig = Field(default_factory=GateConfig)
    legs: LegsConfig = Field(default_factory=LegsConfig)
    sizing: SizingConfig = Field(default_factory=SizingConfig)
    signal: SignalConfig = Field(default_factory=SignalConfig)
    exit: ExitConfig = Field(default_factory=ExitConfig)
    funding: FundingConfig = Field(default_factory=FundingConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    paper: PaperConfig = Field(default_factory=PaperConfig)
    recon: ReconConfig = Field(default_factory=ReconConfig)

    @property
    def is_live(self) -> bool:
        return self.mode.lower() == "live"

    @property
    def root(self) -> Path:
        return ROOT

    def abspath(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else ROOT / p


def _load_secrets(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(
    config_path: Path | str = DEFAULT_CONFIG,
    secrets_path: Path | str = DEFAULT_SECRETS,
    mode_override: str | None = None,
) -> AppConfig:
    """加载配置。mode_override 优先级最高（命令行 --mode live）。"""
    cfg_path = Path(config_path)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    secrets = _load_secrets(Path(secrets_path))

    # secrets 覆盖 yaml
    raw.setdefault("gate", {})
    raw["gate"]["api_key"] = secrets.get("GATE_API_KEY", raw["gate"].get("api_key", ""))
    raw["gate"]["api_secret"] = secrets.get("GATE_API_SECRET", raw["gate"].get("api_secret", ""))
    raw.setdefault("mt5", {})
    for key, env in (("login", "MT5_LOGIN"), ("password", "MT5_PASSWORD"), ("server", "MT5_SERVER")):
        val = secrets.get(env)
        if val:
            raw["mt5"][key] = int(val) if key == "login" else val
    raw.setdefault("notify", {})
    raw["notify"]["wecom_webhook"] = secrets.get(
        "WECOM_WEBHOOK", raw["notify"].get("wecom_webhook", "")
    )

    # 双 MT5 方案的腿凭证：SECRETS 优先于 yaml
    raw.setdefault("legs", {})
    for leg_key, prefix in (("short_leg", "SHORT_LEG"), ("long_leg", "LONG_LEG")):
        leg = raw["legs"].get(leg_key)
        if not isinstance(leg, dict):
            continue
        for key, env in (
            ("login", f"{prefix}_LOGIN"),
            ("password", f"{prefix}_PASSWORD"),
            ("server", f"{prefix}_SERVER"),
        ):
            val = secrets.get(env)
            if val:
                leg[key] = int(val) if key == "login" else val

    if mode_override:
        raw["mode"] = mode_override

    cfg = AppConfig(**raw)
    _validate(cfg)
    return cfg


def _validate(cfg: AppConfig) -> None:
    if cfg.mode not in ("live", "paper"):
        raise ValueError(f"mode 只能是 live/paper，当前 {cfg.mode!r}")
    if cfg.is_live:
        if cfg.legs.is_dual:
            # 双 MT5 方案不需要 Gate 凭证
            for leg in (cfg.legs.short_leg, cfg.legs.long_leg):
                if not leg.terminal_path:
                    raise ValueError(f"live 模式必须配置 legs 终端路径（{leg.name}）")
        else:
            if not cfg.gate.has_credentials:
                raise ValueError("live 模式必须提供 Gate API key/secret（config/secrets.env）")
        if not cfg.notify.wecom_webhook:
            # 告警缺失不应阻断交易，但必须在启动日志里明确警告
            pass
    if cfg.sizing.gate_leverage < 1:
        raise ValueError("gate_leverage 必须 >= 1")
    if cfg.execution.allow_market_order:
        # 不阻断，但明确警告已在 engine 启动日志中打印
        pass
    # 高杠杆（>5x）允许配置，但实际杠杆由 hard_cap_notional_usd 与账户权益决定。
    # 安全前提：hard_cap / Gate 权益 ≤ 3~4（实际杠杆），启动时 engine 会打印警告。


def default_config_path() -> Path:
    return DEFAULT_CONFIG
