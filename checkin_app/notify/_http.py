"""Safe HTTP errors shared by notification senders (D-07/D-08)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

import httpx

_SENSITIVE_REQUEST = ContextVar("notification_sensitive_request", default=False)


class _RequestLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # D-07: httpx INFO logs the URL and httpcore DEBUG logs request paths.
        # Suppress only this sender's task context; unrelated HTTP logs retain
        # their configured levels and handlers.
        return not _SENSITIVE_REQUEST.get()


for _logger_name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_logger_name).addFilter(_RequestLogFilter())



class DeliveryError(RuntimeError):
    """Public error contains only local labels/codes, never URLs or API bodies."""


class JsonSender:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None,
                 client: httpx.AsyncClient | None = None,
                 proxy: str | None = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 retry_delays: tuple[float, ...] = (1, 2, 4)) -> None:
        if client is not None and proxy is not None:
            raise DeliveryError("注入通知客户端时不能另设代理")
        self._owns_client = client is None
        try:
            self.client = client or httpx.AsyncClient(
                transport=transport, timeout=10, follow_redirects=False,
                trust_env=False, proxy=proxy,
            )
        except (ValueError, ImportError):
            # Proxy authentication and endpoint details must never enter errors.
            raise DeliveryError("通知代理配置无效或不可用") from None
        self.sleep = sleep
        self.retry_delays = retry_delays

    async def _request(self, method: str, url: str, *, retry_statuses: frozenset[int] = frozenset(),
                       timeout: float = 10, **kwargs: Any) -> dict[str, Any]:
        for attempt in range(len(self.retry_delays) + 1):
            context_token = _SENSITIVE_REQUEST.set(True)
            try:
                response = await self.client.request(method, url, timeout=timeout, **kwargs)
            except (httpx.HTTPError, ValueError):
                raise DeliveryError("通知网络请求失败") from None
            finally:
                _SENSITIVE_REQUEST.reset(context_token)
            valid_json = True
            try:
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                valid_json, body = False, {}
            if response.status_code in retry_statuses and attempt < len(self.retry_delays):
                delay = self.retry_delays[attempt]
                try:
                    hinted = body.get("parameters", {}).get("retry_after", response.headers.get("retry-after", 0))
                    delay = max(delay, min(300, float(hinted)))
                except (TypeError, ValueError, AttributeError):
                    pass
                await self.sleep(delay)
                continue
            if response.status_code == 401:
                # A token can expire behind a proxy returning non-JSON errors.
                raise AuthenticationError("通知访问令牌失效")
            if not response.is_success:
                raise DeliveryError(f"通知 API 请求失败 (HTTP {response.status_code})")
            if not valid_json:
                raise DeliveryError("通知响应格式错误")
            return body
        raise DeliveryError("通知 API 重试次数已用尽")  # pragma: no cover

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


class AuthenticationError(DeliveryError):
    pass
