"""Offline tests for notification delivery observability, safe errors and sender hygiene."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session

import checkin_app.web as web_package
from checkin_app.bot.commands import BotAdminGate
from checkin_app.core.notifications import NotificationService, SafeUserError
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, NotifyChannelModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.notify._http import DeliveryError
from checkin_app.notify.dispatcher import NotificationDispatcher
from checkin_app.web import WebSettings, create_app
from checkin_app.web.runtime import WebServices
from checkin_app.web.timefmt import display_time


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "obs.db"))
    box = SecretBox(tmp_path / "obs.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [datetime(2026, 11, 29, 12, 0, tzinfo=UTC)]
    clock = lambda: now[0]
    with factory() as session:
        account = AccountModel(name="测试账号", site_key="agentrouter", secret_cipher=b"unused")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="success", message="ok", created_at=clock())
        session.add(run)
        session.commit()
        run_id = run.id
    service = NotificationService(factory, box, clock=clock)
    yield engine, factory, box, service, now, clock, run_id
    engine.dispose()


def add_channel(env, name="TG 渠道", **fields):
    return env[3].create_channel(
        kind="telegram",
        name=name,
        chat_id="123456",
        token="123:obs-private-token",
        **fields,
    )


def add_outbox(env, **fields):
    _, factory, _, _, _, clock, run_id = env
    has_attempt = hasattr(NotificationOutboxModel, "last_attempt_at")
    last_attempt_at = fields.pop("last_attempt_at", None)
    defaults = {
        "run_id": run_id,
        "channel_id": None,
        "channel_kind": "telegram",
        "payload": {"status": "failed", "secret_hint": "never-query-payload"},
        "status": "pending",
        "retry_count": 0,
        "last_error": None,
        "created_at": clock(),
        "sent_at": None,
        "next_retry_at": None,
    }
    defaults.update(fields)
    if has_attempt:
        defaults["last_attempt_at"] = last_attempt_at
    with factory() as session:
        row = NotificationOutboxModel(**defaults)
        session.add(row)
        session.commit()
        return row.id


def test_delivery_summary_separates_sent_suppressed_pending_failed_and_unassigned(env):
    _, _, _, service, _, clock, _ = env
    now = clock()
    ch1 = add_channel(env, name="渠道一")
    ch2 = add_channel(env, name="渠道二")
    ch3 = add_channel(env, name="空渠道")

    # 1. Real sent in window -> sent=1
    add_outbox(env, channel_id=ch1["id"], status="sent", sent_at=now - timedelta(hours=1), last_attempt_at=now - timedelta(hours=1))
    # 2. Policy suppressed in window -> suppressed=1 (not sent, not last_error)
    add_outbox(env, channel_id=ch1["id"], status="sent", last_error="policy_suppressed", sent_at=now - timedelta(hours=2), last_attempt_at=now - timedelta(hours=2))
    # 3. Terminal failure in window -> failed=1
    fail_at = now - timedelta(minutes=30)
    add_outbox(env, channel_id=ch1["id"], status="failed", last_error="delivery_failed", created_at=now - timedelta(hours=2), last_attempt_at=fail_at)
    # 4. Old pending row (48h old!) with retry schedule -> still counted in pending, earliest next_retry_at
    retry_early = now + timedelta(minutes=5)
    retry_late = now + timedelta(minutes=20)
    add_outbox(env, channel_id=ch1["id"], status="pending", created_at=now - timedelta(hours=48), last_error="delivery_failed", next_retry_at=retry_late, last_attempt_at=now - timedelta(minutes=40))
    add_outbox(env, channel_id=ch1["id"], status="pending", created_at=now - timedelta(hours=1), next_retry_at=retry_early)
    # 5. Terminal rows outside 24h window -> excluded from window counts & errors
    add_outbox(env, channel_id=ch2["id"], status="sent", created_at=now - timedelta(hours=30), sent_at=now - timedelta(hours=26), last_attempt_at=now - timedelta(hours=26))
    add_outbox(env, channel_id=ch2["id"], status="failed", last_error="delivery_failed", created_at=now - timedelta(hours=30), last_attempt_at=now - timedelta(hours=25))
    # 6. Unassigned failures (no_enabled_channel & channel_deleted) in window -> failed & unassigned_failed
    add_outbox(env, channel_id=None, status="failed", last_error="no_enabled_channel", created_at=now - timedelta(hours=1), last_attempt_at=now - timedelta(hours=1))
    add_outbox(env, channel_id=None, status="failed", last_error="channel_deleted", created_at=now - timedelta(minutes=10), last_attempt_at=now - timedelta(minutes=10))
    # 7. Unassigned policy_suppressed (from _expand) in window -> global suppressed only
    add_outbox(env, channel_id=None, status="sent", last_error="policy_suppressed", sent_at=now - timedelta(minutes=5), last_attempt_at=now - timedelta(minutes=5))
    # 8. Unassigned pending row -> global pending only
    add_outbox(env, channel_id=None, status="pending", created_at=now - timedelta(hours=36))

    summary = service.get_delivery_summary(window_hours=24)
    assert summary["sent"] == 1
    assert summary["suppressed"] == 2
    assert summary["pending"] == 3
    assert summary["failed"] == 3
    assert summary["unassigned_failed"] == 2
    assert set(summary["channels"]) == {ch1["id"]}

    c1 = summary["channels"][ch1["id"]]
    assert c1["sent"] == 1
    assert c1["suppressed"] == 1
    assert c1["pending"] == 2
    assert c1["failed"] == 1
    assert c1["last_error"] == "delivery_failed"
    assert c1["next_retry_at"] == retry_early
    if hasattr(NotificationOutboxModel, "last_attempt_at"):
        assert c1["last_failed_at"] == fail_at
    else:
        assert c1["last_failed_at"] is None

    # list_channels & get_channel attach delivery dict with zero defaults
    listed = {item["id"]: item for item in service.list_channels()}
    assert listed[ch1["id"]]["delivery"] == c1
    assert listed[ch2["id"]]["delivery"] == {
        "sent": 0, "suppressed": 0, "pending": 0, "failed": 0,
        "last_error": None, "last_failed_at": None, "next_retry_at": None,
    }
    assert listed[ch3["id"]]["delivery"] == listed[ch2["id"]]["delivery"]
    assert service.get_channel(ch1["id"])["delivery"] == c1
    assert service.get_channel(ch3["id"])["delivery"] == listed[ch3["id"]]["delivery"]


def test_delivery_summary_legacy_rows_do_not_fabricate_last_failed_at(env):
    _, _, _, service, _, clock, _ = env
    now = clock()
    ch = add_channel(env)
    # Legacy failed row has no last_attempt_at: counted via created_at, but last_failed_at stays None.
    add_outbox(
        env,
        channel_id=ch["id"],
        status="failed",
        last_error="delivery_failed",
        created_at=now - timedelta(hours=2),
        sent_at=None,
        last_attempt_at=None,
    )
    summary = service.get_delivery_summary(window_hours=24)
    assert summary["failed"] == 1
    assert summary["channels"][ch["id"]]["failed"] == 1
    assert summary["channels"][ch["id"]]["last_error"] == "delivery_failed"
    assert summary["channels"][ch["id"]]["last_failed_at"] is None


def test_delivery_summary_uses_last_attempt_at_for_window_and_last_failed_at(env):
    _, _, _, service, _, clock, _ = env
    now = clock()
    ch = add_channel(env)
    # Created 30h ago, but final failure happened 1h ago -> must be inside 24h window with exact last_failed_at.
    attempt_time = now - timedelta(hours=1)
    add_outbox(
        env,
        channel_id=ch["id"],
        status="failed",
        last_error="delivery_failed",
        created_at=now - timedelta(hours=30),
        last_attempt_at=attempt_time,
    )
    summary = service.get_delivery_summary(window_hours=24)
    assert summary["failed"] == 1
    assert summary["channels"][ch["id"]]["last_failed_at"] == attempt_time
    assert summary["channels"][ch["id"]]["last_failed_at"].tzinfo == UTC


def test_delivery_summary_sanitizes_raw_errors_and_never_loads_payload_or_secrets(env):
    engine, _, _, service, _, clock, _ = env
    now = clock()
    channels = [add_channel(env, name=f"渠道-{idx}") for idx in range(5)]
    # Inject a corrupted raw error string containing secret-like content.
    add_outbox(
        env,
        channel_id=channels[0]["id"],
        status="failed",
        last_error="https://open.feishu.cn/hook/leaked-secret-value token=abc",
        created_at=now - timedelta(minutes=15),
    )

    executed_sql: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        summary = service.get_delivery_summary(window_hours=24)
        summary_queries = list(executed_sql)
        executed_sql.clear()
        listed = service.list_channels()
        list_queries = list(executed_sql)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert summary["channels"][channels[0]["id"]]["last_error"] == "delivery_failed"
    assert listed[0]["delivery"]["last_error"] == "delivery_failed"
    assert "leaked-secret-value" not in str(summary)
    assert "leaked-secret-value" not in str(listed)

    # get_delivery_summary must never select payload or secret_cipher
    assert summary_queries
    for sql in summary_queries:
        low = sql.lower()
        assert "payload" not in low
        assert "secret_cipher" not in low

    # list_channels fetches channels once and outbox summary once (no N+1)
    outbox_queries = [sql for sql in list_queries if "notification_outbox" in sql.lower()]
    assert len(outbox_queries) == 1
    assert "payload" not in outbox_queries[0].lower()


@pytest.mark.parametrize("bad_window", [0, -5, True, False, float("nan"), float("inf"), 24 * 366])
def test_delivery_summary_rejects_invalid_window_hours(env, bad_window):
    with pytest.raises(SafeUserError) as exc:
        env[3].get_delivery_summary(window_hours=bad_window)
    assert exc.value.code == "invalid_window_hours"
    assert isinstance(exc.value, ValueError)


def test_safe_user_error_on_config_errors_without_echoing_secrets(env):
    service = env[3]
    ch = add_channel(env)
    newer = service.update_channel(ch["id"], chat_id="654321", expected_revision=ch["revision"])
    assert newer["config"]["chat_id"] == "654321"

    with pytest.raises(SafeUserError) as rev_err:
        service.update_channel(ch["id"], token="top-secret-new-token", expected_revision=ch["revision"])
    assert rev_err.value.code == "revision_conflict"
    assert "刷新页面" in rev_err.value.public_message
    assert "top-secret-new-token" not in str(rev_err.value) + rev_err.value.public_message

    with pytest.raises(SafeUserError) as inc_err:
        service.update_channel(ch["id"], clear_fields=["token"])
    assert inc_err.value.code == "incomplete_configuration"
    assert "凭据" in inc_err.value.public_message

    with pytest.raises(SafeUserError) as hook_err:
        service.create_channel(kind="feishu_hook", webhook_url="https://evil.example/super-secret-hook")
    assert hook_err.value.code == "invalid_webhook_url"
    assert "super-secret-hook" not in str(hook_err.value) + hook_err.value.public_message

    with pytest.raises(SafeUserError) as proxy_err:
        service.update_channel(ch["id"], proxy_url="ftp://user:secret-pass@proxy.example:21")
    assert proxy_err.value.code == "invalid_proxy"
    assert "代理地址无效" in proxy_err.value.public_message
    assert "secret-pass" not in str(proxy_err.value) + proxy_err.value.public_message


async def test_dispatcher_begin_immediate_last_attempt_and_prunes_deleted_senders(env, monkeypatch):
    engine, factory, box, service, now, clock, _ = env
    runner_spy = AsyncMock(side_effect=AssertionError("Notification dispatcher must never run checkins"))
    monkeypatch.setattr(CheckinRunner, "execute", runner_spy)

    ch1 = add_channel(env, name="将被删除")
    ch2 = add_channel(env, name="保持启用")
    senders: dict[int, object] = {}

    def make_sender(channel, secrets):
        sender = type("FakeSender", (), {"sendMessage": AsyncMock(), "aclose": AsyncMock()})()
        senders[channel.id] = sender
        return sender

    dispatcher = NotificationDispatcher(factory, box, clock=clock, sender_factory=make_sender)
    add_outbox(env, channel_id=None, status="pending")

    sql_log: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        sql_log.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await dispatcher.tick() == 2
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert any("BEGIN IMMEDIATE" in stmt.upper() for stmt in sql_log)
    assert set(dispatcher._senders) == {ch1["id"], ch2["id"]}

    # Verify last_attempt_at recorded on successful sends
    with factory() as session:
        rows = session.query(NotificationOutboxModel).all()
        assert len(rows) == 2
        for row in rows:
            assert row.last_attempt_at is not None
            assert row.last_attempt_at.replace(tzinfo=UTC) == clock()

    # Delete ch1 -> next tick must close and evict ch1's cached sender without closing ch2
    service.delete_channel(ch1["id"])
    assert await dispatcher.tick() == 0
    assert ch1["id"] not in dispatcher._senders
    assert ch2["id"] in dispatcher._senders
    senders[ch1["id"]].aclose.assert_awaited_once()
    senders[ch2["id"]].aclose.assert_not_awaited()

    # Disable ch2 -> next tick must also close ch2's sender
    service.update_channel(ch2["id"], enabled=False)
    assert await dispatcher.tick() == 0
    assert dispatcher._senders == {}
    senders[ch2["id"]].aclose.assert_awaited_once()

    # With no enabled channels, new outbox row fails as no_enabled_channel with last_attempt_at
    now[0] += timedelta(minutes=10)
    unassigned_id = add_outbox(env, channel_id=None, status="pending")
    assert await dispatcher.tick() == 0
    with factory() as session:
        unassigned = session.get(NotificationOutboxModel, unassigned_id)
        assert unassigned.status == "failed" and unassigned.last_error == "no_enabled_channel"
        assert unassigned.last_attempt_at is not None
        assert unassigned.last_attempt_at.replace(tzinfo=UTC) == clock()
    summary = service.get_delivery_summary(window_hours=24)
    assert summary["unassigned_failed"] == 1
    assert summary["failed"] == 1
    runner_spy.assert_not_awaited()
    await dispatcher.stop()


async def test_dispatcher_sender_cache_is_bounded(env, monkeypatch):
    _, factory, box, _, _, clock, _ = env
    monkeypatch.setattr("checkin_app.notify.dispatcher._MAX_CACHED_SENDERS", 2)
    created = []

    def make_sender(channel, secrets):
        sender = type("BoundedSender", (), {"sendMessage": AsyncMock(), "aclose": AsyncMock()})()
        created.append((channel.id, sender))
        return sender

    c1 = add_channel(env, name="C1")
    c2 = add_channel(env, name="C2")
    c3 = add_channel(env, name="C3")
    dispatcher = NotificationDispatcher(factory, box, clock=clock, sender_factory=make_sender)
    with factory() as session:
        m1 = session.get(NotifyChannelModel, c1["id"])
        m2 = session.get(NotifyChannelModel, c2["id"])
        m3 = session.get(NotifyChannelModel, c3["id"])
    await dispatcher._sender(m1)
    await dispatcher._sender(m2)
    assert len(dispatcher._senders) == 2
    await dispatcher._sender(m3)
    assert len(dispatcher._senders) == 2
    assert c1["id"] not in dispatcher._senders
    assert set(dispatcher._senders) == {c2["id"], c3["id"]}
    created[0][1].aclose.assert_awaited_once()
    await dispatcher.stop()
    created[1][1].aclose.assert_awaited_once()
    created[2][1].aclose.assert_awaited_once()


def test_web_notifications_displays_channel_health_and_unassigned_warning_safely(tmp_path):
    admin_token = "obs-admin-token"
    settings = WebSettings(
        _env_file=None,
        admin_token=admin_token,
        db_url=f"sqlite:///{tmp_path}/web-obs.db",
        secret_key_path=tmp_path / "web-obs.key",
        instance_lock_path=tmp_path / "web-obs.lock",
        background_tasks_enabled=False,
    )
    engine = init_db(create_db_engine(settings.db_url))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(settings.secret_key_path)
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    clock = lambda: now
    notifications = NotificationService(factory, box, clock=clock)
    ch = notifications.create_channel(
        kind="telegram",
        name="健康测试渠道",
        chat_id="-100999",
        token="12345:web-obs-secret-token",
    )
    with factory() as session:
        account = AccountModel(name="账号A", site_key="agentrouter", secret_cipher=b"unused")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="failed", message="err", created_at=now)
        session.add(run)
        session.flush()
        session.add(NotificationOutboxModel(
            run_id=run.id, channel_id=ch["id"], channel_kind="telegram",
            payload={"secret": "never-in-html"}, status="sent", sent_at=now - timedelta(minutes=10), created_at=now - timedelta(minutes=10),
        ))
        session.add(NotificationOutboxModel(
            run_id=run.id, channel_id=ch["id"], channel_kind="telegram",
            payload={"secret": "never-in-html"}, status="failed", last_error="delivery_failed", created_at=now - timedelta(minutes=5),
        ))
        session.add(NotificationOutboxModel(
            run_id=run.id, channel_id=ch["id"], channel_kind="telegram",
            payload={"secret": "never-in-html"}, status="pending", last_error="delivery_failed",
            next_retry_at=now + timedelta(minutes=15), created_at=now - timedelta(minutes=2),
        ))
        session.commit()

    runner = CheckinRunner(factory, box, site_interval=(0, 0))
    services = WebServices(AccountService(factory, box), CheckinService(factory, runner), SiteService(factory, box), BotAdminGate(factory), notifications)
    try:
        with TestClient(create_app(settings, services=services)) as client:
            client.headers["X-Admin-Token"] = admin_token
            response = client.get("/notifications")
            assert response.status_code == 200
            # Each delivery count is rendered in the channel card; assert the
            # numbers themselves rather than the surrounding prose.
            assert "近 24 小时：" in response.text
            for label, value in (("成功", "1"), ("跳过", "0"), ("失败", "1"), ("待重试", "1")):
                assert f"{label} <b class=\"num\">{value}</b>" in response.text
            assert "delivery_failed" in response.text
            assert "下次重试" in response.text
            assert "never-in-html" not in response.text
            assert "web-obs-secret-token" not in response.text
    finally:
        engine.dispose()

    # Direct template render with delivery_summary verifies unassigned_failed alert and unknown error code sanitization
    # Release checks relocate tests away from the source tree; use the loaded package.
    templates_dir = Path(web_package.__file__).resolve().parent / "templates"
    templates = Jinja2Templates(directory=str(templates_dir))
    templates.env.filters["display_time"] = display_time
    rendered = templates.get_template("_notifications.html").render(
        csrf_token="csrf-placeholder",
        channels=[{
            "id": 1, "name": "渠道A", "kind": "telegram", "enabled": True, "strategy": "always",
            "config": {"chat_id": "123"}, "has_secret": {"token": True, "proxy_url": False},
            "proxy_url": None, "credentials_readable": True, "revision": "0" * 64, "managed_by": "web",
            "delivery": {
                "sent": 2, "suppressed": 1, "pending": 0, "failed": 1,
                "last_error": "RAW_SENSITIVE_LEAK_TOKEN_XYZ",
                "last_failed_at": now - timedelta(minutes=3),
                "next_retry_at": None,
            },
        }],
        delivery_summary={"sent": 2, "suppressed": 1, "pending": 0, "failed": 3, "unassigned_failed": 2, "channels": {}},
    )
    assert "近 24 小时有 2 条通知因无可用或已删除渠道投递失败" in rendered
    assert "no_enabled_channel" in rendered and "channel_deleted" in rendered
    assert "RAW_SENSITIVE_LEAK_TOKEN_XYZ" not in rendered
    assert "<code>delivery_failed</code>" in rendered
    assert "最近失败：" in rendered


def test_delivery_summary_handles_non_utc_offset_timestamps_accurately(tmp_path):
    db_path = tmp_path / "offset.db"
    engine = init_db(create_db_engine(db_path))
    box = SecretBox(tmp_path / "offset.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    # Current time: 2026-11-29 12:00:00Z -> 24h cutoff is 2026-11-28 12:00:00Z
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    service = NotificationService(factory, box, clock=lambda: now)
    ch = service.create_channel(kind="telegram", name="Offset TG", chat_id="100", token="123:tok")
    with factory() as session:
        account = AccountModel(name="A", site_key="agentrouter", secret_cipher=b"x")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="success", created_at=now)
        session.add(run)
        session.commit()
        run_id = run.id

    con = sqlite3.connect(db_path)
    # 1) Negative offset: 2026-11-28 05:00:00-08:00 == 2026-11-28 13:00:00Z (INSIDE 24h window, lexical string < cutoff!)
    con.execute(
        "INSERT INTO notification_outbox (run_id, channel_id, channel_kind, payload, status, retry_count, last_error, created_at, last_attempt_at) "
        "VALUES (?, ?, 'telegram', '{}', 'failed', 5, 'delivery_failed', '2026-11-28 05:00:00-08:00', '2026-11-28 05:00:00-08:00')",
        (run_id, ch["id"]),
    )
    # 2) Positive offset: 2026-11-28 19:00:00+08:00 == 2026-11-28 11:00:00Z (OUTSIDE 24h window, lexical string > cutoff!)
    con.execute(
        "INSERT INTO notification_outbox (run_id, channel_id, channel_kind, payload, status, retry_count, last_error, created_at, last_attempt_at) "
        "VALUES (?, ?, 'telegram', '{}', 'failed', 5, 'delivery_failed', '2026-11-28 19:00:00+08:00', '2026-11-28 19:00:00+08:00')",
        (run_id, ch["id"]),
    )
    con.commit()
    con.close()

    try:
        summary = service.get_delivery_summary(window_hours=24)
        assert summary["failed"] == 1
        assert summary["channels"][ch["id"]]["failed"] == 1
        assert summary["channels"][ch["id"]]["last_failed_at"] == datetime(2026, 11, 28, 13, 0, tzinfo=UTC)
    finally:
        engine.dispose()


async def test_dispatcher_stop_serializes_with_lock_and_blocks_post_stop_calls(env):
    _, factory, box, _, _, clock, _ = env
    ch = add_channel(env, name="并发停机渠道")
    entered, release = asyncio.Event(), asyncio.Event()
    cached_sender = type("CachedSender", (), {"sendMessage": AsyncMock(), "aclose": AsyncMock()})()
    test_sender_closed = AsyncMock()

    async def slow_test_send(chat, text):
        entered.set()
        await release.wait()

    test_sender = type("TestSender", (), {"sendMessage": staticmethod(slow_test_send), "aclose": test_sender_closed})()
    created_count = [0]

    def make_sender(channel, secrets):
        created_count[0] += 1
        return cached_sender if created_count[0] == 1 else test_sender

    dispatcher = NotificationDispatcher(factory, box, clock=clock, sender_factory=make_sender)
    # Populate cached sender first
    add_outbox(env, channel_id=ch["id"], status="pending")
    assert await dispatcher.tick() == 1
    assert ch["id"] in dispatcher._senders

    # Start concurrent test_channel() holding _lock, then call stop()
    test_task = asyncio.create_task(dispatcher.test_channel(ch["id"]))
    await asyncio.wait_for(entered.wait(), 1)
    stop_task = asyncio.create_task(dispatcher.stop())
    await asyncio.sleep(0)
    # stop() must wait on _lock before clearing/closing cached senders
    assert not stop_task.done()
    cached_sender.aclose.assert_not_awaited()

    release.set()
    await asyncio.gather(test_task, stop_task)
    test_sender_closed.assert_awaited_once()
    cached_sender.aclose.assert_awaited_once()
    assert dispatcher._senders == {}

    # Post-stop tick and test_channel must fail closed without creating/leaking new senders
    add_outbox(env, channel_id=ch["id"], status="pending")
    assert await dispatcher.tick() == 0
    assert dispatcher._senders == {}
    with pytest.raises(DeliveryError, match="正在停止"):
        await dispatcher.test_channel(ch["id"])
    assert dispatcher._senders == {}


async def test_dispatcher_orphan_pending_channel_terminates_as_channel_deleted_without_retrying(tmp_path):
    db_path = tmp_path / "orphan.db"
    engine = init_db(create_db_engine(db_path))
    box = SecretBox(tmp_path / "orphan.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    clock = lambda: now
    service = NotificationService(factory, box, clock=clock)
    ch = service.create_channel(kind="telegram", name="Orphan", chat_id="100", token="123:tok")
    with factory() as session:
        account = AccountModel(name="A", site_key="agentrouter", secret_cipher=b"x")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="failed", created_at=now)
        session.add(run)
        session.flush()
        row = NotificationOutboxModel(
            run_id=run.id, channel_id=ch["id"], channel_kind="telegram",
            payload={"status": "failed"}, status="pending", created_at=now,
        )
        session.add(row)
        session.commit()
        row_id = row.id

    # Simulate an orphan pending row whose channel row vanished outside NotificationService.delete_channel
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = OFF")
    con.execute("DELETE FROM notify_channels WHERE id = ?", (ch["id"],))
    con.commit()
    con.close()

    try:
        dispatcher = NotificationDispatcher(factory, box, clock=clock)
        assert await dispatcher.tick() == 1
        with factory() as session:
            final = session.get(NotificationOutboxModel, row_id)
            assert final.status == "failed"
            assert final.last_error == "channel_deleted"
            assert final.channel_id is None
            assert final.next_retry_at is None
            assert final.retry_count == 0
            assert final.last_attempt_at.replace(tzinfo=UTC) == now
        # Must never retry again on next tick
        assert await dispatcher.tick() == 0
        summary = service.get_delivery_summary(window_hours=24)
        assert summary["unassigned_failed"] == 1
        assert summary["pending"] == 0
        await dispatcher.stop()
    finally:
        engine.dispose()

