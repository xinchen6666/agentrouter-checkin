"""Telegram Bot API over native asynchronous httpx (no extra dependency)."""

from __future__ import annotations

import html
import inspect
import logging
from collections.abc import Callable
from typing import Any

from checkin_app.notify._http import DeliveryError, JsonSender

_LOG = logging.getLogger(__name__)


class TelegramBot(JsonSender):
    def __init__(self, token: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._base_url = f"https://api.telegram.org/bot{token}"

    async def _api(self, method: str, payload: dict, *, timeout: float = 10):
        data = await self._request("POST", f"{self._base_url}/{method}", json=payload,
                                   timeout=timeout, retry_statuses=frozenset({429}))
        if data.get("ok") is not True:
            raise DeliveryError("Telegram API 拒绝请求")
        return data.get("result")

    async def sendMessage(self, chat_id: str | int, text: str, parse_mode: str | None = "HTML") -> dict:
        if parse_mode not in {"HTML", None}:
            raise DeliveryError("Telegram 仅支持纯文本或 HTML 转义模式")
        payload = {"chat_id": chat_id, "text": html.escape(text, quote=False) if parse_mode == "HTML" else text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return await self._api("sendMessage", payload)

    async def getUpdates(self, offset: int | None = None, timeout: int = 30) -> list[dict]:
        if not isinstance(timeout, int) or not 0 <= timeout <= 50:
            raise DeliveryError("Telegram 轮询超时参数无效")
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        result = await self._api("getUpdates", payload, timeout=timeout + 10)
        if not isinstance(result, list):
            raise DeliveryError("Telegram 轮询响应格式错误")
        return result

    async def deleteMessage(self, chat_id: str | int, message_id: int) -> bool:
        return bool(await self._api("deleteMessage", {"chat_id": chat_id, "message_id": message_id}))

    @staticmethod
    async def dispatch_update(update: dict, on_message: Callable) -> bool:
        """Only ordinary user messages become commands; edits never rerun them."""
        message = update.get("message")
        if not isinstance(message, dict):
            return False
        user, chat = message.get("from", {}), message.get("chat", {})
        if user.get("is_bot") or not isinstance(message.get("text"), str):
            return False
        if user.get("id") is None or chat.get("id") is None or message.get("message_id") is None:
            return False
        try:
            result = on_message(chat["id"], user["id"], message["text"], message["message_id"])
            if inspect.isawaitable(result):
                await result
            return True
        except Exception:
            _LOG.warning("Telegram 单条消息处理失败")
            return False

    send_message = sendMessage
    get_updates = getUpdates
    delete_message = deleteMessage
