from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

_LEVEL_TEXT = {"ok": "恢复正常", "warn": "警告", "danger": "危险"}
_WINDOW_SECONDS = 600


def risk_level(uni_mmr, warn, danger) -> str | None:
    try:
        value = Decimal(str(uni_mmr))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    if value < Decimal(str(danger)):
        return "danger"
    if value < Decimal(str(warn)):
        return "warn"
    return "ok"


def feishu_payload(text: str, secret: str = "", now: int | None = None) -> dict:
    payload = {"msg_type": "text", "content": {"text": text}}
    if secret:
        stamp = str(int(time.time() if now is None else now))
        key = f"{stamp}\n{secret}".encode("utf-8")
        payload["timestamp"] = stamp
        payload["sign"] = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode("ascii")
    return payload


def _post_json(url: str, payload: dict, timeout: float = 5) -> bool:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read().decode("utf-8") or "{}")
    return int(body.get("code", body.get("StatusCode", 0)) or 0) == 0


class Alerter:
    """写告警表，配置了飞书群机器人就发一条。同一账户、同一类、同一档 10 分钟内只发一次。"""

    def __init__(self, store, webhook: str | None = None, secret: str | None = None, sender=_post_json, clock=time.time):
        self.store = store
        self.webhook = os.environ.get("HEDGE_FEISHU_WEBHOOK", "") if webhook is None else webhook
        self.secret = os.environ.get("HEDGE_FEISHU_SECRET", "") if secret is None else secret
        self.sender = sender
        self.clock = clock

    @property
    def configured(self) -> bool:
        return bool(self.webhook)

    def notify(self, account: str, kind: str, level: str, message: str, *, dedupe: bool = True) -> bool:
        if dedupe and self._recent(account, kind, level):
            return False
        sent = False
        if self.webhook:
            text = f"【对冲操作台·{_LEVEL_TEXT.get(level, level)}】{account}：{message}"
            try:
                sent = bool(self.sender(self.webhook, feishu_payload(text, self.secret)))
            except Exception:
                sent = False
        self.store.add_alert(account=account, level=level, kind=kind, message=message, sent=sent)
        return True

    def track_risk(self, account: str, uni_mmr, warn, danger) -> str | None:
        level = risk_level(uni_mmr, warn, danger)
        if level is None:
            return None
        key = f"risk_level:{account}"
        previous = self.store.get_setting(key) or "ok"
        if level != previous:
            self.store.set_setting(key, level)
            if level == "ok":
                self.notify(account, "risk", "ok", f"保证金率回到 {uni_mmr}", dedupe=False)
            else:
                self.notify(account, "risk", level, f"保证金率 {uni_mmr}，警戒线 {warn}，危险线 {danger}")
        elif level != "ok":
            self.notify(account, "risk", level, f"保证金率仍是 {uni_mmr}")
        return level

    def _recent(self, account: str, kind: str, level: str) -> bool:
        last = self.store.last_alert_ts(account, kind, level)
        if not last:
            return False
        try:
            stamp = datetime.fromisoformat(last)
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return self.clock() - stamp.timestamp() < _WINDOW_SECONDS
