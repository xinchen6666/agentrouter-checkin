"""Offline httpx token lifecycle, backoff and Feishu interactive payloads."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from checkin_app.notify._http import DeliveryError
from checkin_app.notify.feishu_app import FeishuAppSender


async def test_token_cached_and_refreshed_five_minutes_early():
    now = [0]
    tokens, messages = [], []
    def handler(request):
        if "tenant_access_token" in request.url.path:
            tokens.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 0, "tenant_access_token": f"t-{len(tokens)}", "expire": 7200})
        messages.append(request.headers["authorization"])
        return httpx.Response(200, json={"code": 0})
    async with FeishuAppSender("app", "private-secret", clock=lambda: now[0], transport=httpx.MockTransport(handler)) as sender:
        await sender.send_text("ou_user", "one")
        now[0] = 6899
        await sender.send_text("ou_user", "two")
        now[0] = 6900
        await sender.send_text(chat_id="oc_chat", text="three")
    assert len(tokens) == 2
    assert messages == ["Bearer t-1", "Bearer t-1", "Bearer t-2"]


async def test_token_refresh_singleflight_for_simultaneous_sends():
    token_calls = []
    async def handler(request):
        if "tenant_access_token" in request.url.path:
            token_calls.append(1)
            await asyncio.sleep(0)
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        return httpx.Response(200, json={"code": 0})
    async with FeishuAppSender("app", "secret", transport=httpx.MockTransport(handler)) as sender:
        await asyncio.gather(*(sender.send_text("ou_a", "test") for _ in range(8)))
    assert len(token_calls) == 1


@pytest.mark.parametrize("invalid", ["code", "http"])
async def test_invalid_token_refreshes_only_once(invalid):
    tokens, calls = [], []
    def handler(request):
        if "tenant_access_token" in request.url.path:
            tokens.append(1)
            return httpx.Response(200, json={"code": 0, "tenant_access_token": f"t{len(tokens)}"})
        calls.append(request.headers["authorization"])
        return httpx.Response(401 if invalid == "http" else 200, json={"code": 99991668, "msg": "private-secret"})
    async with FeishuAppSender("app", "private-secret", transport=httpx.MockTransport(handler)) as sender:
        with pytest.raises(DeliveryError) as error:
            await sender.send_text("ou_a", "test")
    assert len(tokens) == len(calls) == 2
    assert "private-secret" not in str(error.value)


async def test_409_429_backoff_and_stable_uuid_then_card_payload():
    attempts, messages = [], []
    sleep = AsyncMock()
    def handler(request):
        if "tenant_access_token" in request.url.path:
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "access"})
        attempts.append(request)
        payload = json.loads(request.content)
        messages.append(payload)
        status = [409, 429, 409, 200][len(attempts) - 1]
        return httpx.Response(status, json={"code": 0 if status == 200 else 1})
    card = {"config": {"wide_screen_mode": True}, "elements": []}
    async with FeishuAppSender("app", "secret", sleep=sleep, transport=httpx.MockTransport(handler)) as sender:
        await sender.send_card(chat_id="oc_chat", card=card)
    assert [call.args[0] for call in sleep.await_args_list] == [1, 2, 4]
    assert len({p["uuid"] for p in messages}) == 1
    assert messages[0]["msg_type"] == "interactive"
    assert messages[0]["receive_id"] == "oc_chat"
    assert json.loads(messages[0]["content"]) == card
    assert attempts[0].url.params["receive_id_type"] == "chat_id"


async def test_retries_are_bounded_and_http_errors_safe():
    calls, sleep = [], AsyncMock()
    def handler(request):
        calls.append(request)
        if "tenant_access_token" in request.url.path:
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "sensitive-access"})
        return httpx.Response(429, json={"msg": "sensitive-access"})
    async with FeishuAppSender("app", "private-secret", sleep=sleep, transport=httpx.MockTransport(handler)) as sender:
        with pytest.raises(DeliveryError) as error:
            await sender.send_text(open_id="ou_user", text="hi")
    assert len(calls) == 5 and sleep.await_count == 3
    assert "sensitive-access" not in str(error.value)


async def test_refresh_can_recover_then_send_with_new_token():
    tokens, sends = [], []
    def handler(request):
        if "tenant_access_token" in request.url.path:
            tokens.append(1)
            return httpx.Response(200, json={"code": 0, "tenant_access_token": f"tok{len(tokens)}"})
        sends.append(request.headers["authorization"])
        return httpx.Response(200, json={"code": 99991668 if len(sends) == 1 else 0})
    async with FeishuAppSender("app", "secret", transport=httpx.MockTransport(handler)) as sender:
        await sender.send_text("ou_user", "ok")
    assert sends == ["Bearer tok1", "Bearer tok2"]


async def test_proxy_non_json_409_and_401_still_backoff_and_refresh():
    tokens, sends, sleep = [], [], AsyncMock()
    def handler(request):
        if "tenant_access_token" in request.url.path:
            tokens.append(1)
            return httpx.Response(200, json={"code": 0, "tenant_access_token": f"tok{len(tokens)}"})
        sends.append(1)
        if len(sends) <= 2:
            return httpx.Response(409 if len(sends) == 1 else 401, text="upstream proxy error")
        return httpx.Response(200, json={"code": 0})
    async with FeishuAppSender("app", "secret", sleep=sleep, transport=httpx.MockTransport(handler)) as sender:
        await sender.send_text("ou_user", "hi")
    assert len(tokens) == 2 and len(sends) == 3
    sleep.assert_awaited_once_with(1)
