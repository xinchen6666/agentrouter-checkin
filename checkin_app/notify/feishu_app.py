"""Feishu application delivery and lark-oapi 1.9.0 inbound event bridge."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from checkin_app.notify._http import AuthenticationError, DeliveryError, JsonSender

_LOG = logging.getLogger(__name__)
_TOKEN_CODES = {99991661, 99991663, 99991664, 99991665, 99991668, 99991671}
_BASE = "https://open.feishu.cn/open-apis"


class FeishuAppSender(JsonSender):
    def __init__(self, app_id: str, app_secret: str, *, clock=time.monotonic,
                 retry_authentication: bool = True, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._app_id, self._app_secret = app_id, app_secret
        self.retry_authentication = retry_authentication
        self.clock = clock
        self._token = ""
        self._refresh_at = 0.0
        self._token_lock = asyncio.Lock()

    async def _access_token(self, *, invalid_token: str | None = None) -> str:
        async with self._token_lock:
            if invalid_token is not None and self._token == invalid_token:
                self._refresh_at = 0
            if self._token and self.clock() < self._refresh_at:
                return self._token
            data = await self._request(
                "POST", f"{_BASE}/auth/v3/tenant_access_token/internal",
                json={"app_id": self._app_id, "app_secret": self._app_secret},
                retry_statuses=frozenset({409, 429}),
            )
            if data.get("code") != 0 or not isinstance(data.get("tenant_access_token"), str) or not data["tenant_access_token"]:
                raise DeliveryError("飞书应用令牌获取失败")
            try:
                lifetime = min(7200.0, max(0.0, float(data.get("expire", 7200))))
            except (TypeError, ValueError):
                raise DeliveryError("飞书应用令牌有效期无效") from None
            self._token = data["tenant_access_token"]
            self._refresh_at = self.clock() + max(0, lifetime - 300)
            return self._token

    @staticmethod
    def _target(receive_id: str | None, receive_id_type: str | None, open_id: str | None, chat_id: str | None) -> tuple[str, str]:
        if sum(value is not None for value in (receive_id, open_id, chat_id)) != 1:
            raise DeliveryError("请指定一个飞书通知目标")
        if open_id is not None:
            receive_id, receive_id_type = open_id, "open_id"
        elif chat_id is not None:
            receive_id, receive_id_type = chat_id, "chat_id"
        receive_id_type = receive_id_type or ("chat_id" if str(receive_id).startswith("oc_") else "open_id")
        if not receive_id or receive_id_type not in {"open_id", "chat_id"}:
            raise DeliveryError("飞书通知目标无效")
        return str(receive_id), receive_id_type

    async def _send(self, receive_id: str | None, content: dict, msg_type: str, *,
                    receive_id_type: str | None = None, open_id: str | None = None, chat_id: str | None = None) -> dict:
        target, target_type = self._target(receive_id, receive_id_type, open_id, chat_id)
        payload = {"receive_id": target, "msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False), "uuid": str(uuid.uuid4())}
        token = await self._access_token()
        for refresh in range(2 if self.retry_authentication else 1):
            try:
                data = await self._request(
                    "POST", f"{_BASE}/im/v1/messages", params={"receive_id_type": target_type},
                    headers={"Authorization": f"Bearer {token}"}, json=payload,
                    retry_statuses=frozenset({409, 429}),
                )
            except AuthenticationError:
                data = {"code": 99991668}
            if self.retry_authentication and data.get("code") in _TOKEN_CODES and refresh == 0:
                token = await self._access_token(invalid_token=token)
                continue
            if data.get("code") != 0:
                raise DeliveryError("飞书应用消息发送失败")
            return data
        raise DeliveryError("飞书应用令牌刷新后仍无效")  # pragma: no cover

    async def send_text(self, receive_id: str | None = None, text: str = "", **target: Any) -> dict:
        return await self._send(receive_id, {"text": text}, "text", **target)

    async def send_card(self, receive_id: str | None = None, card: dict | None = None, **target: Any) -> dict:
        return await self._send(receive_id, card or {}, "interactive", **target)


def build_ws_client(app_id: str, app_secret: str, on_message: Callable):
    """Build a real SDK client with auto_reconnect enabled.

    lark-oapi 1.9.0 invokes P2 handlers synchronously. The callback receives
    (open_id, chat_id, text, message_id); legacy three-argument callbacks remain
    supported, but Bot services always take four to preserve deduplication.
    `Client.start()` is blocking and has no public stop method in 1.9.0; the
    FeishuBotService owns its SDK thread/loop and shuts it down explicitly.
    """
    import lark_oapi as lark

    try:
        callback_loop = asyncio.get_running_loop()
    except RuntimeError:
        callback_loop = None
    try:
        inspect.signature(on_message).bind("", "", "", "")
        include_id = True
    except (TypeError, ValueError):
        include_id = False

    def receive(data) -> None:
        try:
            event = data.event
            sender, message = event.sender, event.message
            if sender.sender_type != "user" or message.message_type not in {"text", "post"}:
                return
            open_id = sender.sender_id.open_id
            if not open_id or not message.chat_id or not message.message_id:
                return
            content = json.loads(message.content)
            text = content.get("text", "") if message.message_type == "text" else json.dumps(content, ensure_ascii=False)
            args = (open_id, message.chat_id, text, message.message_id) if include_id else (open_id, message.chat_id, text)
            result = on_message(*args)
            if inspect.isawaitable(result):
                target_loop = callback_loop or asyncio.get_running_loop()

                async def guarded():
                    try:
                        await result
                    except Exception:
                        _LOG.warning("飞书消息回调处理失败")

                if target_loop.is_closed():
                    if inspect.iscoroutine(result):
                        result.close()
                    return
                asyncio.run_coroutine_threadsafe(guarded(), target_loop)
        except Exception:
            # D-07: do not log event contents, exception messages or credentials.
            _LOG.warning("飞书消息解析失败")

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(receive).build()
    return lark.ws.Client(app_id, app_secret, event_handler=handler,
                          log_level=lark.LogLevel.ERROR, auto_reconnect=True)
