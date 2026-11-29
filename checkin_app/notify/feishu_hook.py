"""Feishu custom group webhook sender; signed payloads and safe errors."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

from checkin_app.notify._http import DeliveryError, JsonSender


def webhook_signature(timestamp: str | int, secret: str) -> str:
    # Feishu's scheme uses timestamp + newline + secret as the HMAC key and
    # an empty message (not the webhook body).
    key = f"{timestamp}\n{secret}".encode("utf-8")
    return base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode("ascii")


class FeishuWebhookSender(JsonSender):
    def __init__(self, webhook_url: str, secret: str | None = None, *, clock=time.time, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._webhook_url = webhook_url
        self._secret = secret
        self.clock = clock

    async def send(self, payload: dict) -> dict:
        data = dict(payload)
        if self._secret:
            timestamp = str(int(self.clock()))
            data.update(timestamp=timestamp, sign=webhook_signature(timestamp, self._secret))
        result = await self._request("POST", self._webhook_url, json=data)
        if result.get("code", result.get("StatusCode")) != 0:
            raise DeliveryError("飞书 Webhook 拒绝通知")
        return result

    async def send_text(self, text: str) -> dict:
        return await self.send({"msg_type": "text", "content": {"text": text}})

    async def send_card(self, card: dict) -> dict:
        # [DECISION] the actual custom-bot API puts an interactive card at the
        # root `card` key; `content` is used only for text messages.
        return await self.send({"msg_type": "interactive", "card": card})


FeishuHookSender = FeishuWebhookSender
