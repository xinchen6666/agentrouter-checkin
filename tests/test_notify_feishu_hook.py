"""Offline custom-bot signatures, real payload shape and D-07 error secrecy."""

import base64
import hashlib
import hmac
import json
import logging

import httpx
import pytest

from checkin_app.notify._http import DeliveryError
from checkin_app.notify.feishu_hook import FeishuWebhookSender


async def test_signature_and_text_payload():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"code": 0})
    async with FeishuWebhookSender("https://open.feishu.cn/open-apis/bot/v2/hook/private-hook", "sign-secret",
                                   clock=lambda: 1234, transport=httpx.MockTransport(handler)) as sender:
        await sender.send_text("通知")
    payload = json.loads(requests[0].content)
    expected = base64.b64encode(hmac.new(b"1234\nsign-secret", b"", hashlib.sha256).digest()).decode()
    assert payload == {"msg_type": "text", "content": {"text": "通知"}, "timestamp": "1234", "sign": expected}
    assert requests[0].extensions["timeout"]["read"] == 10


async def test_card_is_at_real_feishu_webhook_card_key():
    seen = []
    transport = httpx.MockTransport(lambda req: (seen.append(json.loads(req.content)), httpx.Response(200, json={"StatusCode": 0}))[1])
    card = {"header": {"title": {"tag": "plain_text", "content": "ok"}}}
    async with FeishuWebhookSender("https://hook.example.test/private", transport=transport) as sender:
        await sender.send_card(card)
    assert seen == [{"msg_type": "interactive", "card": card}]


@pytest.mark.parametrize("mode", ["network", "business", "http", "invalid"])
async def test_d7_webhook_url_never_echoed(mode, caplog):
    # D-07: upstream errors may echo a complete secret-bearing webhook URL.
    caplog.set_level(logging.DEBUG)
    hook = "https://hook.example.test/super-private-hook"
    def handler(request):
        if mode == "network":
            raise httpx.ConnectError(hook, request=request)
        if mode == "business":
            return httpx.Response(200, json={"code": 19021, "msg": hook})
        if mode == "invalid":
            return httpx.Response(200, text=hook)
        return httpx.Response(500, json={"msg": hook})
    async with FeishuWebhookSender(hook, transport=httpx.MockTransport(handler)) as sender:
        with pytest.raises(DeliveryError) as error:
            await sender.send_text("test")
    assert "super-private-hook" not in str(error.value) + caplog.text
