"""D-08: persistent notifications recover and retry without any runner calls."""

import asyncio
import copy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlmodel import Session, select

from checkin_app.core.events import AsyncEventBus
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import CheckinService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, NotifyChannelModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.notify.dispatcher import NotificationDispatcher


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "notify.db"))
    box = SecretBox(tmp_path / "notify.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [datetime(2026, 11, 29, 4, tzinfo=UTC)]
    clock = lambda: now[0]
    with factory() as session:
        account = AccountModel(name="主账户", site_key="agentrouter", secret_cipher=b"unused")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="failed", message="snapshot-public", created_at=clock())
        session.add(run)
        session.commit()
        run_id = run.id
    yield factory, box, now, clock, run_id
    engine.dispose()


def channel(env, *, kind="feishu_hook", strategy="always", **options):
    with env[0]() as session:
        item = NotifyChannelModel(kind=kind, strategy=strategy, secret_cipher=env[1].encrypt({"webhook_url": "https://hook.example.test/private"}), **options)
        session.add(item)
        session.commit()
        return item.id


def enqueue(env, *, channel_id=None, status="failed", **options):
    payload = {"status": status, "account_name": "主账户", "site_name": "AgentRouter", "masked_message": "public", "run_id": env[4], "needs_attention": status == "failed"}
    with env[0]() as session:
        row = NotificationOutboxModel(run_id=env[4], channel_id=channel_id, payload=payload, **options)
        session.add(row)
        session.commit()
        return row.id


def row(env, row_id):
    with env[0]() as session:
        return session.get(NotificationOutboxModel, row_id)


def make(env, sender, **kwargs):
    return NotificationDispatcher(env[0], env[1], clock=env[3], sender_factory=lambda channel, secrets: sender, **kwargs)


async def test_d8_success_marks_sent_without_triggering_runner(env, monkeypatch):
    # D-08: delivery can only update the outbox, never trigger a check-in.
    spies = [AsyncMock(side_effect=AssertionError("D8 runner called")) for _ in range(3)]
    monkeypatch.setattr(CheckinRunner, "execute", spies[0])
    monkeypatch.setattr(CheckinService, "trigger_checkin", spies[1])
    monkeypatch.setattr(CheckinService, "trigger_all", spies[2])
    target = channel(env)
    item = enqueue(env, channel_id=target)
    sender = type("Sender", (), {"send_text": AsyncMock()})()
    dispatcher = make(env, sender)
    assert await dispatcher.tick() == 1
    result = row(env, item)
    assert result.status == "sent" and result.sent_at is not None and result.retry_count == 0
    assert result.last_error is None and result.next_retry_at is None
    assert await dispatcher.tick() == 0
    sender.send_text.assert_awaited_once()
    for spy in spies:
        spy.assert_not_awaited()
    with env[0]() as session:
        assert len(session.exec(select(RunLogModel)).all()) == 1


async def test_d8_retry_delay_schedule_then_terminal_and_error_secrecy(env):
    target = channel(env)
    item = enqueue(env, channel_id=target)
    send = AsyncMock(side_effect=RuntimeError("https://private-hook token=private-token"))
    dispatcher = make(env, type("Sender", (), {"send_text": send})())
    for failures, minutes in enumerate((1, 5, 15, 60), start=1):
        await dispatcher.tick()
        result = row(env, item)
        assert result.status == "pending" and result.retry_count == failures
        assert result.last_error == "delivery_failed"
        assert result.next_retry_at.replace(tzinfo=UTC) == env[3]() + timedelta(minutes=minutes)
        assert await dispatcher.tick() == 0
        env[2][0] += timedelta(minutes=minutes)
    await dispatcher.tick()
    final = row(env, item)
    assert final.status == "failed" and final.retry_count == 5 and final.next_retry_at is None
    assert send.await_count == 5
    assert await dispatcher.tick() == 0


async def test_d8_restart_recovers_backlog_and_future_retry(env):
    # D-08: no event replay is needed; a new dispatcher reads DB retry state.
    target = channel(env)
    item = enqueue(env, channel_id=target)
    first = make(env, type("Sender", (), {"send_text": AsyncMock(side_effect=OSError("offline"))})())
    await first.tick()
    await first.stop()
    successful = AsyncMock()
    second = make(env, type("Sender", (), {"send_text": successful})())
    assert await second.tick() == 0
    env[2][0] += timedelta(minutes=1)
    assert await second.tick() == 1
    assert row(env, item).status == "sent"
    successful.assert_awaited_once()


async def test_d8_fanout_preserves_snapshot_and_successful_channels_not_resent(env):
    first, second = channel(env), channel(env)
    item = enqueue(env)
    snapshot = copy.deepcopy(row(env, item).payload)
    send_first, send_second = AsyncMock(), AsyncMock(side_effect=OSError("offline"))
    senders = {first: type("Sender", (), {"send_text": send_first})(), second: type("Sender", (), {"send_text": send_second})()}
    dispatcher = NotificationDispatcher(env[0], env[1], clock=env[3], sender_factory=lambda c, s: senders[c.id])
    assert await dispatcher.tick() == 2
    with env[0]() as session:
        rows = session.exec(select(NotificationOutboxModel).order_by(NotificationOutboxModel.id)).all()
        assert [r.status for r in rows] == ["sent", "pending"]
        assert all(r.payload == snapshot for r in rows)
        assert [r.channel_id for r in rows] == [first, second]
    send_second.side_effect = None
    env[2][0] += timedelta(minutes=1)
    await dispatcher.tick()
    assert send_first.await_count == 1 and send_second.await_count == 2


async def test_channel_policy_suppression_and_no_channel_diagnostics(env):
    target = channel(env, strategy="fail_only")
    item = enqueue(env, status="success")
    sender = type("Sender", (), {"send_text": AsyncMock()})()
    await make(env, sender).tick()
    assert row(env, item).last_error == "policy_suppressed" and row(env, item).status == "sent"
    sender.send_text.assert_not_awaited()
    with env[0]() as session:
        existing = session.get(NotifyChannelModel, target)
        existing.enabled = False
        session.add(existing)
        session.commit()
    another = enqueue(env)
    await make(env, sender).tick()
    assert row(env, another).status == "failed" and row(env, another).last_error == "no_enabled_channel"


@pytest.mark.parametrize("batch_size", [1, 100])
async def test_suppressed_batch_cannot_consume_next_unassigned_alert(env, batch_size):
    target = channel(env, strategy="fail_only")
    with env[0]() as session:
        session.add_all(NotificationOutboxModel(run_id=env[4], payload={"status": "success"})
                        for _ in range(batch_size))
        session.commit()
    alert = enqueue(env, status="failed")
    sender = type("Sender", (), {"send_text": AsyncMock()})()
    dispatcher = make(env, sender, batch_size=batch_size)
    try:
        await dispatcher.tick()
        pending = row(env, alert)
        assert pending.status == "pending" and pending.channel_id is None
        assert pending.last_error is None and pending.last_attempt_at is None
        assert await dispatcher.tick() == 1
        assert await dispatcher.tick() == 0
        delivered = row(env, alert)
        assert delivered.status == "sent" and delivered.channel_id == target
        sender.send_text.assert_awaited_once()
    finally:
        await dispatcher.stop()


async def test_db_is_authoritative_events_only_wake_and_stop_unsubscribes(env):
    bus = AsyncEventBus()
    channel(env)
    item = enqueue(env)
    sent = asyncio.Event()
    async def send(text):
        sent.set()
    sender = type("Sender", (), {"send_text": staticmethod(send)})()
    dispatcher = make(env, sender, event_bus=bus, tick_seconds=30)
    await dispatcher.start()
    await asyncio.wait_for(sent.wait(), 1)
    assert row(env, item).status == "sent"
    sent.clear()
    second = enqueue(env)
    await bus.publish("checkin_finished", {"status": "wrong", "masked_message": "never-use-event"})
    await asyncio.wait_for(sent.wait(), 1)
    assert row(env, second).status == "sent"
    await dispatcher.stop()
    assert bus.subscriber_count == 0


async def test_actual_encrypted_hook_and_telegram_routing_offline(env):
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"code": 0, "ok": True, "result": {}})
    with env[0]() as session:
        session.add(NotifyChannelModel(kind="telegram", strategy="always", config={"chat_id": 123}, secret_cipher=env[1].encrypt({"token": "private-token"})))
        session.add(NotifyChannelModel(kind="feishu_hook", strategy="always", config={"message_type": "interactive"}, secret_cipher=env[1].encrypt({"webhook_url": "https://hook.example.test/private"})))
        session.commit()
    enqueue(env)
    dispatcher = NotificationDispatcher(env[0], env[1], clock=env[3], transport=httpx.MockTransport(handler))
    await dispatcher.tick()
    assert len(requests) == 2
    await dispatcher.stop()
