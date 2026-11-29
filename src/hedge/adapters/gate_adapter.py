"""Gate 适配器：签名、行情、限价下单、持仓、资金费率。

要点：
- Gate API v4 签名：HMAC-SHA512(Method\nURL\nQuery\nHexEncode(SHA512(body))\nTimestamp)，headers KEY/Timestamp/SIGN
- size 必须整数（XAU_USDT enable_decimal=false），负数开空
- from/to/limit 不能同时给；资金费率 from 不得早于 180 天
- 手续费：maker -0.0075%（返佣），taker +0.075% → 必须用限价单
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any

import requests

log = logging.getLogger(__name__)

_TIF_GTC = "gtc"
_TIF_IOC = "ioc"


class GateError(RuntimeError):
    def __init__(self, message: str, status: int = 0, label: str = ""):
        super().__init__(message)
        self.status = status
        self.label = label


@dataclass
class GateContractSpec:
    name: str
    quanto_multiplier: float
    order_size_min: int
    order_size_max: int
    enable_decimal: bool
    leverage_max: float
    maintenance_rate: float
    maker_fee_rate: float
    taker_fee_rate: float
    order_price_round: float
    order_price_deviate: float
    funding_interval: int
    funding_next_apply: int
    funding_rate: float
    funding_rate_indicative: float
    funding_offset: int
    mark_price: float
    last_price: float
    index_price: float
    risk_limit_base: float
    risk_limit_max: float
    raw: dict[str, Any]

    @property
    def oz_per_contract(self) -> float:
        return self.quanto_multiplier

    @property
    def min_oz(self) -> float:
        return self.order_size_min * self.quanto_multiplier

    @property
    def size_step(self) -> float:
        """下单 size 的最小步进（整数张时为 1）。"""
        return 1.0 if not self.enable_decimal else 0.1

    def contracts_for_oz(self, oz: float) -> int:
        """盎司 -> 张数（整数，向下取整，保证不超出目标名义）。"""
        n = oz / self.quanto_multiplier
        return int(n // 1) if not self.enable_decimal else round(n, 1)

    def oz_for_contracts(self, contracts: float) -> float:
        return contracts * self.quanto_multiplier


@dataclass
class GateOrder:
    id: str
    contract: str
    size: float
    price: float
    status: str
    tif: str
    left: float
    create_at: int
    text: str = ""

    @property
    def is_filled(self) -> bool:
        return self.status == "finished"

    @property
    def is_open(self) -> bool:
        return self.status == "open"


@dataclass
class GatePosition:
    contract: str
    size: float          # 正=多 负=空
    entry_price: float
    leverage: float
    unrealized_pnl: float
    realised_pnl: float
    margin: float
    mode: str
    liquidation_price: float = 0.0
    raw: dict[str, Any] | None = None

    @property
    def oz(self) -> float:
        return abs(self.size) * 0.0001

    @property
    def is_short(self) -> bool:
        return self.size < 0


@dataclass
class GateAccount:
    total: float
    unrealised_pnl: float
    position_margin: float
    order_margin: float
    available: float
    currency: str
    in_dual_mode: bool
    enable_credit: bool
    position_initial_margin: float
    maintenance_rate: float
    raw: dict[str, Any] | None = None

    @property
    def equity(self) -> float:
        return self.total + self.unrealised_pnl


class GateAdapter:
    """Gate API v4 薄客户端。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        self._spec: GateContractSpec | None = None

    # ---------------- 签名与请求 ----------------

    def _sign(self, method: str, path: str, query: str, body: str) -> dict[str, str]:
        # Gate API v4 签名串：Method\nURL\nQuery\nHexEncode(SHA512(body))\nTimestamp
        # URL 需含 /api/v4 前缀（官方文档示例已按此实现验证）
        ts = str(int(time.time()))
        body_hash = hashlib.sha512(body.encode("utf-8")).hexdigest()
        payload = f"{method}\n/api/v4{path}\n{query}\n{body_hash}\n{ts}"
        mac = hmac.new(
            self.cfg.api_secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha512,
        ).hexdigest()
        return {"KEY": self.cfg.api_key, "Timestamp": ts, "SIGN": mac}

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        signed: bool = True,
    ) -> Any:
        query = ""
        if params:
            query = "&".join(f"{k}={v}" for k, v in params.items())
        body_str = ""
        if body is not None:
            import json

            body_str = json.dumps(body, separators=(",", ":"))
        headers = {"Content-Type": "application/json"}
        if signed:
            if not self.cfg.has_credentials:
                raise GateError("缺少 Gate API 凭证")
            headers.update(self._sign(method, path, query, body_str))

        url = f"{self.cfg.base_url}{path}"
        if query:
            url = f"{url}?{query}"

        last_exc: Exception | None = None
        for attempt in range(1, self.cfg.max_retries + 1):
            try:
                resp = self.session.request(
                    method, url, data=body_str or None, headers=headers,
                    timeout=self.cfg.timeout_s,
                )
            except requests.RequestException as e:
                last_exc = e
                if attempt < self.cfg.max_retries:
                    time.sleep(self.cfg.retry_backoff_s * attempt)
                    continue
                raise GateError(f"网络错误: {e}") from e

            # Gate 下单成功返回 201 Created（其他接口 200）
            if resp.status_code in (200, 201):
                try:
                    return resp.json()
                except ValueError as e:
                    raise GateError(f"响应解析失败: {resp.text[:200]}") from e

            try:
                payload = resp.json()
                label = payload.get("label", "")
                msg = payload.get("message", resp.text[:300])
            except ValueError:
                label, msg = "", resp.text[:300]

            # 限频/网关类错误可重试
            if resp.status_code in (429, 500, 502, 503) and attempt < self.cfg.max_retries:
                time.sleep(self.cfg.retry_backoff_s * attempt)
                continue
            raise GateError(f"{label}: {msg}", status=resp.status_code, label=label)

        raise GateError(f"请求失败: {last_exc}")

    # ---------------- 公开行情 ----------------

    def get_contract(self) -> GateContractSpec | None:
        """拉取合约规格（无需签名）。"""
        path = f"/futures/{self.cfg.settle}/contracts/{self.cfg.contract}"
        raw = self._request("GET", path, signed=False)
        spec = GateContractSpec(
            name=raw["name"],
            quanto_multiplier=float(raw["quanto_multiplier"]),
            order_size_min=int(raw["order_size_min"]),
            order_size_max=int(raw["order_size_max"]),
            enable_decimal=bool(raw["enable_decimal"]),
            leverage_max=float(raw["leverage_max"]),
            maintenance_rate=float(raw["maintenance_rate"]),
            maker_fee_rate=float(raw["maker_fee_rate"]),
            taker_fee_rate=float(raw["taker_fee_rate"]),
            order_price_round=float(raw["order_price_round"]),
            order_price_deviate=float(raw["order_price_deviate"]),
            funding_interval=int(raw["funding_interval"]),
            funding_next_apply=int(raw["funding_next_apply"]),
            funding_rate=float(raw["funding_rate"]),
            funding_rate_indicative=float(raw["funding_rate_indicative"]),
            funding_offset=int(raw.get("funding_offset", 0)),
            mark_price=float(raw["mark_price"]),
            last_price=float(raw["last_price"]),
            index_price=float(raw["index_price"]),
            risk_limit_base=float(raw.get("risk_limit_base", 0)),
            risk_limit_max=float(raw.get("risk_limit_max", 0)),
            raw=raw,
        )
        self._spec = spec
        return spec

    @property
    def spec(self) -> GateContractSpec | None:
        return self._spec

    def get_order_book(self, limit: int = 20) -> dict[str, Any]:
        path = f"/futures/{self.cfg.settle}/order_book"
        return self._request(
            "GET", path, params={"contract": self.cfg.contract, "limit": limit}, signed=False
        )

    def get_ticker(self) -> dict[str, Any]:
        path = f"/futures/{self.cfg.settle}/tickers"
        raw = self._request("GET", path, params={"contract": self.cfg.contract}, signed=False)
        return raw[0] if isinstance(raw, list) else raw

    # ---------------- 私有账户与持仓 ----------------

    def get_account(self) -> GateAccount:
        path = f"/futures/{self.cfg.settle}/accounts"
        raw = self._request("GET", path)
        return GateAccount(
            total=float(raw["total"]),
            unrealised_pnl=float(raw["unrealised_pnl"]),
            position_margin=float(raw["position_margin"]),
            order_margin=float(raw["order_margin"]),
            available=float(raw["available"]),
            currency=raw.get("currency", "USDT"),
            in_dual_mode=bool(raw.get("in_dual_mode", False)),
            enable_credit=bool(raw.get("enable_credit", False)),
            position_initial_margin=float(raw.get("position_initial_margin", 0)),
            maintenance_rate=float(raw.get("maintenance_rate", 0)),
            raw=raw,
        )

    def get_positions(self) -> list[GatePosition]:
        path = f"/futures/{self.cfg.settle}/positions"
        raw = self._request("GET", path)
        out: list[GatePosition] = []
        for p in raw:
            if p.get("contract") != self.cfg.contract:
                continue
            out.append(
                GatePosition(
                    contract=p["contract"],
                    size=float(p["size"]),
                    entry_price=float(p["entry_price"]),
                    leverage=float(p.get("leverage", 0)),
                    unrealized_pnl=float(p.get("unrealised_pnl", 0)),
                    realised_pnl=float(p.get("realised_pnl", 0)),
                    margin=float(p.get("position_margin", 0)),
                    mode=p.get("mode", ""),
                    liquidation_price=float(p.get("liquidation_price", 0)),
                    raw=p,
                )
            )
        return out

    def set_leverage(self, leverage: float, cross: bool = False) -> bool:
        """设置合约杠杆。Gate v4 规定参数为 query：
        逐仓：leverage=N；全仓：leverage=0 + cross_leverage_limit=N。
        """
        path = f"/futures/{self.cfg.settle}/positions/{self.cfg.contract}/leverage"
        if cross:
            params = {"leverage": "0", "cross_leverage_limit": str(int(leverage))}
        else:
            params = {"leverage": str(leverage)}
        try:
            self._request("POST", path, params=params)
            return True
        except GateError as e:
            log.warning("设置杠杆失败(可能已是目标值): %s", e)
            return False

    # ---------------- 下单 ----------------

    @staticmethod
    def _norm_text(text: str) -> str:
        """Gate 要求 text 以 t- 开头（自定义订单标识），否则 INVALID_PARAM_VALUE。"""
        if not text.startswith("t-"):
            text = "t-" + text
        return text[:28]

    def place_limit_short(
        self, contracts: int, price: float, tif: str = _TIF_GTC, text: str = "hedge"
    ) -> GateOrder:
        """挂限价空单。contracts 必须为整数（enable_decimal=false）。"""
        size = -int(abs(contracts))
        body = {
            "contract": self.cfg.contract,
            "size": size,
            "price": f"{price:.2f}",
            "tif": tif,
            "text": self._norm_text(text),
        }
        raw = self._request("POST", f"/futures/{self.cfg.settle}/orders", body=body)
        return self._parse_order(raw)

    def place_limit_long(
        self, contracts: int, price: float, tif: str = _TIF_GTC, text: str = "hedge"
    ) -> GateOrder:
        """挂限价多单。"""
        body = {
            "contract": self.cfg.contract,
            "size": int(abs(contracts)),
            "price": f"{price:.2f}",
            "tif": tif,
            "text": self._norm_text(text),
        }
        raw = self._request("POST", f"/futures/{self.cfg.settle}/orders", body=body)
        return self._parse_order(raw)

    def place_market_short(self, contracts: int, text: str = "hedge") -> GateOrder:
        """市价空单（不推荐，taker 成本高）。"""
        body = {
            "contract": self.cfg.contract,
            "size": -int(abs(contracts)),
            "price": "0",
            "tif": _TIF_IOC,
            "text": self._norm_text(text),
        }
        raw = self._request("POST", f"/futures/{self.cfg.settle}/orders", body=body)
        return self._parse_order(raw)

    def place_market_long(self, contracts: int, text: str = "hedge") -> GateOrder:
        body = {
            "contract": self.cfg.contract,
            "size": int(abs(contracts)),
            "price": "0",
            "tif": _TIF_IOC,
            "text": self._norm_text(text),
        }
        raw = self._request("POST", f"/futures/{self.cfg.settle}/orders", body=body)
        return self._parse_order(raw)

    def _parse_order(self, raw: dict[str, Any]) -> GateOrder:
        return GateOrder(
            id=str(raw["id"]),
            contract=raw["contract"],
            size=float(raw["size"]),
            price=float(raw.get("price", 0)),
            status=raw.get("status", ""),
            tif=raw.get("tif", ""),
            left=float(raw.get("left", 0)),
            create_at=int(raw.get("create_at", 0)),
            text=raw.get("text", ""),
        )

    def get_order(self, order_id: str) -> GateOrder | None:
        path = f"/futures/{self.cfg.settle}/orders/{order_id}"
        try:
            raw = self._request("GET", path)
            return self._parse_order(raw)
        except GateError:
            return None

    def get_open_orders(self) -> list[GateOrder]:
        path = f"/futures/{self.cfg.settle}/orders"
        raw = self._request("GET", path, params={"contract": self.cfg.contract, "status": "open"})
        return [self._parse_order(o) for o in raw]

    def cancel_order(self, order_id: str) -> bool:
        path = f"/futures/{self.cfg.settle}/orders/{order_id}"
        try:
            self._request("DELETE", path)
            return True
        except GateError as e:
            log.warning("撤单失败 %s: %s", order_id, e)
            return False

    def cancel_all_orders(self) -> int:
        path = f"/futures/{self.cfg.settle}/orders"
        try:
            self._request("DELETE", path, params={"contract": self.cfg.contract})
            return 0
        except GateError as e:
            log.warning("全撤失败: %s", e)
            return 0

    # ---------------- 资金费率 ----------------

    def funding_rate_history(
        self, from_ts: int, to_ts: int, limit: int | None = None
    ) -> list[tuple[int, float]]:
        """拉取资金费率历史（公开接口，无需签名）。

        注意：from/to/limit 不能同时给；from 不得早于 180 天。
        """
        path = f"/futures/{self.cfg.settle}/funding_rate"
        params: dict[str, Any] = {"contract": self.cfg.contract, "from": from_ts, "to": to_ts}
        if limit is not None:
            params.pop("from", None)
            params.pop("to", None)
            params["limit"] = limit
        raw = self._request("GET", path, params=params, signed=False)
        return [(int(x["t"]), float(x["r"])) for x in raw]

    def funding_rate_paged(
        self, from_ts: int, to_ts: int, window_days: int = 20
    ) -> list[tuple[int, float]]:
        """分窗向后翻页拉取完整区间（必须用这个，不能直接 from+to+limit）。"""
        out: dict[int, float] = {}
        end = to_ts
        day = 86_400
        while end > from_ts:
            frm = max(end - window_days * day, from_ts)
            try:
                for t, r in self.funding_rate_history(frm, end):
                    out[t] = r
            except GateError as e:
                log.warning("资金费率分窗拉取失败 %d~%d: %s", frm, end, e)
                break
            end = frm - 1
            if frm <= from_ts:
                break
        return sorted(out.items())

    def funding_rate_latest(self) -> list[tuple[int, float]]:
        """最新若干条资金费率（公开接口）。"""
        path = f"/futures/{self.cfg.settle}/funding_rate"
        raw = self._request(
            "GET", path, params={"contract": self.cfg.contract, "limit": 100}, signed=False
        )
        return [(int(x["t"]), float(x["r"])) for x in raw]
