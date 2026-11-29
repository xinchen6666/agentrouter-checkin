"""Native Telegram API mocks: escaping, 429, polling and D-07 redaction."""

import json
import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from checkin_app.notify._http import DeliveryError
from checkin_app.notify.telegram import TelegramBot


async def test_send_message_html_escape_and_delete():
    requests = []
    def handler(req):
        requests.append(req)
        return httpx.Response(200, json={"ok": True, "result": True if req.url.path.endswith("deleteMessage") else {"message_id": 1}})
    async with TelegramBot("token", transport=httpx.MockTransport(handler)) as bot:
        assert await bot.sendMessage(123, '<b>A&B</b> "hello"') == {"message_id": 1}
        assert await bot.deleteMessage(123, 1)
    assert json.loads(requests[0].content) == {"chat_id": 123, "text": '&lt;b&gt;A&amp;B&lt;/b&gt; "hello"', "parse_mode": "HTML"}
    assert json.loads(requests[1].content) == {"chat_id": 123, "message_id": 1}


async def test_long_poll_offset_timeouts_and_receive_callback():
    seen, callback = [], AsyncMock()
    update = {"update_id": 44, "message": {"message_id": 6, "from": {"id": 8}, "chat": {"id": 9}, "text": "/status"}}
    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"ok": True, "result": [update]})
    async with TelegramBot("token", transport=httpx.MockTransport(handler)) as bot:
        updates = await bot.getUpdates(40, timeout=30)
        assert await bot.dispatch_update(updates[0], callback)
    assert json.loads(seen[0].content) == {"offset": 40, "timeout": 30, "allowed_updates": ["message"]}
    assert seen[0].extensions["timeout"]["read"] == 40
    callback.assert_awaited_once_with(9, 8, "/status", 6)


async def test_429_retry_after():
    calls, sleep = [], AsyncMock()
    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}}) if len(calls) < 3 else httpx.Response(200, json={"ok": True, "result": {}})
    async with TelegramBot("token", transport=httpx.MockTransport(handler), sleep=sleep) as bot:
        await bot.sendMessage("chat", "hello")
    assert [call.args[0] for call in sleep.await_args_list] == [3, 3]


@pytest.mark.parametrize("mode", ["network", "http", "business", "json"])
async def test_d7_token_never_in_error_or_logs(mode, caplog):
    # D-07: Bot tokens live in HTTP URL paths, never in public/logged errors.
    caplog.set_level(logging.DEBUG)
    token = "sensitive-telegram-token"
    def handler(request):
        if mode == "network":
            raise httpx.ReadTimeout(str(request.url), request=request)
        if mode == "json":
            return httpx.Response(200, text=token)
        return httpx.Response(500 if mode == "http" else 200, json={"ok": False, "description": token})
    async with TelegramBot(token, transport=httpx.MockTransport(handler)) as bot:
        with pytest.raises(DeliveryError) as error:
            await bot.sendMessage("chat", "hi")
    assert token not in str(error.value) + caplog.text


async def test_non_message_bot_and_edited_updates_are_ignored():
    callback = AsyncMock()
    for update in ({"edited_message": {}}, {"message": {"text": "/status", "from": {"id": 1, "is_bot": True}}}, {"message": {"photo": []}}):
        assert not await TelegramBot.dispatch_update(update, callback)
    callback.assert_not_awaited()


async def test_d7_successful_request_also_hides_token_but_other_http_logs_remain(caplog):
    # D-07: success requests are just as sensitive as failed requests.
    caplog.set_level(logging.DEBUG)
    token = "success-sensitive-token"
    def handler(request):
        logging.getLogger("httpcore.http11").debug("request path %s", request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {}})
    async with TelegramBot(token, transport=httpx.MockTransport(handler)) as bot:
        await bot.sendMessage(123, "hi")
    assert token not in caplog.text
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as ordinary:
        await ordinary.get("https://public.example.test/ordinary-request")
    assert "ordinary-request" in caplog.text
