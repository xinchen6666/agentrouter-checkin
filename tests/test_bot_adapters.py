"""Offline adapters: SDK message IDs, built-in reconnect and service shutdown."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from checkin_app.bot.feishu_ws import FeishuBotService
from checkin_app.bot.telegram_poll import TelegramPollService
from checkin_app.notify.feishu_app import build_ws_client


def event_payload(*, message_id="om_one", message_type="text", content=None, sender_type="user"):
    return json.dumps({"schema": "2.0", "header": {"event_id": "event", "event_type": "im.message.receive_v1", "create_time": "1", "token": "", "tenant_key": ""},
                       "event": {"sender": {"sender_id": {"open_id": "ou_user"}, "sender_type": sender_type},
                                 "message": {"chat_id": "oc_chat", "message_id": message_id, "message_type": message_type,
                                             "content": json.dumps(content or {"text": "/status"}, ensure_ascii=False)}}}, ensure_ascii=False).encode()


async def test_real_sdk_1_9_handler_and_message_id_no_network():
    callback = AsyncMock()
    client = build_ws_client("app", "secret", callback)
    assert client._auto_reconnect is True
    client._event_handler._do_without_validation(event_payload())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    callback.assert_awaited_once_with("ou_user", "oc_chat", "/status", "om_one")
    client._event_handler._do_without_validation(event_payload(sender_type="app"))
    client._event_handler._do_without_validation(event_payload(message_type="image"))
    client._event_handler._do_without_validation(event_payload(message_id=""))
    assert callback.await_count == 1


async def test_sdk_supports_three_argument_legacy_callback_and_bad_content():
    called = []
    def legacy(open_id, chat_id, text):
        called.append((open_id, chat_id, text))
    client = build_ws_client("app", "secret", legacy)
    client._event_handler._do_without_validation(event_payload())
    assert called == [("ou_user", "oc_chat", "/status")]
    # Exception swallowed inside our adapter, connection handling can continue.
    malformed = json.loads(event_payload())
    malformed["event"]["message"]["content"] = "not-json"
    client._event_handler._do_without_validation(json.dumps(malformed).encode())


async def test_feishu_service_thread_lifecycle_and_one_bad_message_survives():
    import lark_oapi.ws.client as sdk
    callback_box = []
    ready, disconnected = asyncio.Event(), []
    class FakeWS:
        _auto_reconnect = True
        def start(self):
            async def forever():
                await asyncio.Future()
            sdk.loop.run_until_complete(forever())
        async def _disconnect(self):
            disconnected.append(1)
    def factory(app, secret, callback):
        callback_box.append(callback)
        return FakeWS()
    router = SimpleNamespace(handle=AsyncMock(side_effect=[RuntimeError("private"), "回复"]))
    sender = SimpleNamespace(send_text=AsyncMock())
    service = FeishuBotService("app", "secret", router, sender=sender, ws_factory=factory)
    await service.start()
    thread = service._thread
    await service.start()
    assert service._thread is thread
    await callback_box[0]("ou_user", "oc_chat", "/status", "m1")
    await callback_box[0]("ou_user", "oc_chat", "/status", "m2")
    sender.send_text.assert_awaited_once_with(chat_id="oc_chat", text="回复")
    await service.stop()
    assert service._thread is None and disconnected == [1]
    assert router.handle.await_count == 2


async def test_telegram_service_network_backoff_offset_and_cancellation():
    sent, waited = asyncio.Event(), asyncio.Event()
    calls, delays = [], []
    update = {"update_id": 10, "message": {"message_id": 2, "chat": {"id": 12}, "from": {"id": 13}, "text": "/checkin"}}
    class Bot:
        async def getUpdates(self, offset, timeout):
            calls.append((offset, timeout))
            if len(calls) == 1:
                raise OSError("private-token")
            if len(calls) == 2:
                return [update, {"update_id": 11, "message": {"photo": []}}]
            waited.set()
            await asyncio.Future()
        async def sendMessage(self, chat_id, text):
            assert (chat_id, text) == (12, "reply")
            sent.set()
    async def sleep(delay):
        delays.append(delay)
        await asyncio.sleep(0)
    router = SimpleNamespace(handle=AsyncMock(return_value="reply"))
    service = TelegramPollService(Bot(), router, sleep=sleep)
    await service.start()
    await asyncio.wait_for(sent.wait(), 1)
    await asyncio.wait_for(waited.wait(), 1)
    assert service.offset == 12
    assert calls == [(None, 30), (None, 30), (12, 30)] and delays == [1]
    router.handle.assert_awaited_once_with("telegram", "13", "12", "/checkin", 2)
    await service.stop()
    assert service._task is None


async def test_telegram_offset_survives_service_restart_and_reply_failure(tmp_path):
    from sqlmodel import Session
    from checkin_app.infra.db import create_db_engine, init_db
    engine = init_db(create_db_engine(tmp_path / "offset.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    reached = asyncio.Event()
    update = {"update_id": 10, "message": {"message_id": 2, "chat": {"id": 12}, "from": {"id": 13}, "text": "/checkin"}}
    calls = []
    class Bot:
        async def getUpdates(self, offset, timeout):
            calls.append(offset)
            if offset is None:
                return [update]
            reached.set()
            await asyncio.Future()
        async def sendMessage(self, *args):
            raise OSError("reply failed")
    router = SimpleNamespace(session_factory=factory, handle=AsyncMock(return_value="reply"))
    first = TelegramPollService(Bot(), router)
    await first.start()
    await asyncio.wait_for(reached.wait(), 2)
    await first.stop()
    reached.clear()
    restarted = TelegramPollService(Bot(), router)
    assert restarted.offset == 11
    await restarted.start()
    await asyncio.wait_for(reached.wait(), 2)
    await restarted.stop()
    assert calls == [None, 11, 11]
    router.handle.assert_awaited_once()
    engine.dispose()
