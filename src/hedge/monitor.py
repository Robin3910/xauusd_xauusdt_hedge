"""企业微信机器人告警。

Webhook 格式：POST https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=XXX
Body: {"msgtype": "markdown", "markdown": {"content": "..."}}
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

import requests

log = logging.getLogger(__name__)

_LEVEL_COLOR = {
    "critical": "🔴 <font color=\"warning\">",
    "warn": "🟠 <font color=\"comment\">",
    "info": "🟢 <font color=\"info\">",
}
_LEVEL_END = {"critical": "</font>", "warn": "</font>", "info": "</font>"}


class Notifier:
    """企业微信 webhook 通知。失败不抛异常，避免影响交易主循环。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.webhook = cfg.notify.wecom_webhook
        self.enabled = cfg.notify.enabled and bool(self.webhook)
        self._last_sent: dict[str, float] = {}
        self.session = requests.Session()
        if not self.webhook:
            log.warning("未配置企业微信 webhook，告警将只写日志")
        elif not self.enabled:
            log.warning("告警已禁用")

    def _dedup(self, key: str) -> bool:
        """返回 True 表示应该发送（未在去重窗口内发过）。"""
        now = time.time()
        last = self._last_sent.get(key, 0.0)
        if now - last < self.cfg.notify.dedup_s:
            return False
        self._last_sent[key] = now
        return True

    def _post(self, content: str) -> bool:
        if not self.enabled:
            log.info("[通知] %s", content.replace("\n", " | "))
            return False
        body = {"msgtype": "markdown", "markdown": {"content": content}}
        try:
            resp = self.session.post(self.webhook, json=body, timeout=10)
            if resp.status_code != 200:
                log.error("企业微信告警失败 HTTP %s: %s", resp.status_code, resp.text[:200])
                return False
            data = resp.json()
            if data.get("errcode") != 0:
                log.error("企业微信告警返回错误: %s", data)
                return False
            return True
        except Exception as e:
            log.error("企业微信告警异常: %s", e)
            return False

    def _send(self, level: str, title: str, content: str, dedup_key: str | None = None) -> None:
        if dedup_key and not self._dedup(dedup_key):
            log.debug("告警去重跳过: %s", dedup_key)
            return
        color = _LEVEL_COLOR.get(level, _LEVEL_COLOR["info"])
        end = _LEVEL_END.get(level, "</font>")
        text = f"### {title}\n{color}{content}{end}"
        self._post(text)

    def info(self, title: str, content: str, dedup_key: str | None = None) -> None:
        self._send("info", title, content, dedup_key)

    def warn(self, title: str, content: str, dedup_key: str | None = None) -> None:
        self._send("warn", title, content, dedup_key)

    def critical(self, title: str, content: str, dedup_key: str | None = None) -> None:
        self._send("critical", title, content, dedup_key)

    def send_raw(self, content: str) -> bool:
        return self._post(content)

    def test(self) -> bool:
        return self._post("### 测试消息\n本消息来自 XAU 对冲系统启动自检。")


def format_position_snapshot(snapshot: dict[str, Any]) -> str:
    """把持仓快照格式化成 markdown。"""
    return (
        f"价差 S_signal: {snapshot.get('s_signal', 0):+.3f} USD/OZ\n"
        f"z-score: {snapshot.get('z', 0):+.2f} (MA {snapshot.get('ma', 0):.3f} / STD {snapshot.get('std', 0):.3f})\n"
        f"Gate 空头: {snapshot.get('gate_oz', 0):.2f} OZ @ {snapshot.get('avg_gate_price', 0):.2f}\n"
        f"MT5 多头: {snapshot.get('mt5_oz', 0):.2f} OZ @ {snapshot.get('avg_mt5_price', 0):.2f}\n"
        f"浮动盈亏: {snapshot.get('unrealized_pnl', 0):+.2f} USD\n"
        f"累计资金费: {snapshot.get('funding_accrued', 0):+.2f} USD\n"
        f"累计手续费: {snapshot.get('fee_paid', 0):.2f} USD\n"
        f"状态: {snapshot.get('state', '-')}"
    )
