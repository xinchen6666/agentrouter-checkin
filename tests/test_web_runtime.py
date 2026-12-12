"""Application lifecycle, configuration, instance lock and encrypted Bot setup."""

import asyncio
import json
import sqlite3
import stat
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import Session, select

from checkin_app.infra.models import NotifyChannelModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.web import WebSettings, create_app
from checkin_app.web import runtime
from checkin_app.web.runtime import InstanceLock, build_runtime


def config(tmp_path, **values):
    defaults = {"_env_file": None, "background_tasks_enabled": True, "admin_token": "lifecycle-private-token", "db_url": f"sqlite:///{tmp_path}/app.db",
                "secret_key_path": tmp_path / "key", "instance_lock_path": tmp_path / "instance.lock"}
    return WebSettings(**{**defaults, **values})


def patch_tasks(monkeypatch, events, failure=None):
    created = {}
    for attr, label in [("CheckinScheduler", "scheduler"), ("NotificationDispatcher", "dispatcher"),
                        ("FeishuBotService", "feishu"), ("TelegramPollService", "telegram")]:
        def factory(*args, _label=label, **kwargs):
            async def start():
                events.append(("start", _label))
                if failure == _label:
                    raise RuntimeError("test-start-failure")
            async def stop():
                events.append(("stop", _label))
            service = type("BackgroundService", (), {})()
            service.start, service.stop = AsyncMock(side_effect=start), AsyncMock(side_effect=stop)
            created[_label] = service
            return service
        monkeypatch.setattr(runtime, attr, factory)
    return created


def test_production_lifespan_starts_and_stops_all_configured_services(tmp_path, monkeypatch):
    events = []
    created = patch_tasks(monkeypatch, events)
    app = create_app(config(tmp_path, feishu_app_id="cli_test", feishu_app_secret="feishu-private",
                            telegram_bot_token="telegram-private"))
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/accounts", headers={"X-Admin-Token": "lifecycle-private-token"}).status_code == 200
        assert events == [("start", "dispatcher"), ("start", "scheduler"), ("start", "feishu"), ("start", "telegram")]
        assert app.state.services.account_service.secret_box is not None
        assert isinstance(app.state.services.admin_auth_store, runtime.AdminAuthStore)
        assert isinstance(app.state.services.site_health, runtime.SiteHealthService)
        assert len(app.state.services.site_service.list_sites()) == 2
    assert events[-4:] == [("stop", "telegram"), ("stop", "feishu"), ("stop", "scheduler"), ("stop", "dispatcher")]
    assert not app.state.ready
    assert all(service.start.await_count == service.stop.await_count == 1 for service in created.values())
    lock = InstanceLock(tmp_path / "instance.lock")
    lock.acquire()
    lock.release()


async def test_failed_reply_waiter_shutdown_still_collects_business_jobs_before_disposing_db():
    events = []
    async def stop_replies():
        events.append("replies")
        raise RuntimeError("reply-stop-failure")
    async def stop_checkins():
        events.append("checkins")
    engine = SimpleNamespace(dispose=Mock(side_effect=lambda: events.append("dispose")))
    services = runtime.WebServices(None, SimpleNamespace(stop=AsyncMock(side_effect=stop_checkins)), None, None)
    assembled = runtime.ApplicationRuntime(services, engine,
                                          SimpleNamespace(stop=AsyncMock()), SimpleNamespace(stop=AsyncMock()),
                                          command_router=SimpleNamespace(stop=AsyncMock(side_effect=stop_replies)))
    with pytest.raises(RuntimeError, match="reply-stop-failure"):
        await assembled.stop()
    assert events == ["replies", "checkins", "dispose"]
    services.checkin_service.stop.assert_awaited_once()
    engine.dispose.assert_called_once()


def test_absent_bot_credentials_skip_bot_initialization(tmp_path, monkeypatch):
    events = []
    created = patch_tasks(monkeypatch, events)
    with TestClient(create_app(config(tmp_path))):
        assert set(created) == {"scheduler", "dispatcher"}
    assert events == [("start", "dispatcher"), ("start", "scheduler"), ("stop", "scheduler"), ("stop", "dispatcher")]


def test_failed_startup_stops_started_services_and_releases_lock(tmp_path, monkeypatch):
    events = []
    patch_tasks(monkeypatch, events, failure="feishu")
    with pytest.raises(RuntimeError, match="test-start-failure"):
        with TestClient(create_app(config(tmp_path, feishu_app_id="cli_test", feishu_app_secret="private"))):
            pass
    assert events == [("start", "dispatcher"), ("start", "scheduler"), ("start", "feishu"),
                      ("stop", "feishu"), ("stop", "scheduler"), ("stop", "dispatcher")]
    lock = InstanceLock(tmp_path / "instance.lock")
    lock.acquire()
    lock.release()


def test_single_instance_lock_blocks_second_worker_and_allows_restart(tmp_path):
    settings = config(tmp_path, background_tasks_enabled=False)
    with TestClient(create_app(settings)) as first:
        assert first.get("/healthz").status_code == 200
        with pytest.raises(RuntimeError, match="Another checkin Web instance"):
            with TestClient(create_app(settings)):
                pass
    with TestClient(create_app(settings)) as restarted:
        assert restarted.get("/healthz").status_code == 200


def test_environment_bot_notification_secrets_encrypted_and_removal_disables_channel(tmp_path):
    settings = config(tmp_path, feishu_app_id="cli_test", feishu_app_secret="feishu-private",
                      feishu_chat_id="oc_test", telegram_bot_token="telegram-private", telegram_chat_id="123",
                      feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/private-hook-id",
                      feishu_webhook_secret="private-signing", notify_strategy="on_change")
    assembled = build_runtime(settings)
    try:
        with Session(assembled.engine) as session:
            channels = session.exec(select(NotifyChannelModel)).all()
            assert len(channels) == 3
            box = SecretBox(settings.secret_key_path)
            for channel in channels:
                assert channel.secret_cipher and channel.enabled and channel.strategy == "on_change"
                assert "private" not in json.dumps(channel.config)
                decrypted = box.decrypt(channel.secret_cipher)
                assert decrypted
                assert b"feishu-private" not in channel.secret_cipher and b"telegram-private" not in channel.secret_cipher
            assert next(channel for channel in channels if channel.kind == "feishu_app").config["chat_id"] == "oc_test"
        contents = (tmp_path / "app.db").read_bytes()
        assert b"feishu-private" not in contents and b"telegram-private" not in contents and b"private-hook-id" not in contents
    finally:
        asyncio.run(assembled.stop())
    reconfigured = build_runtime(config(tmp_path))
    try:
        with Session(reconfigured.engine) as session:
            assert all(not channel.enabled for channel in session.exec(select(NotifyChannelModel)).all())
    finally:
        asyncio.run(reconfigured.stop())


def test_custom_site_env_is_validated_through_site_service(tmp_path):
    values = [{"key": "custom", "name": "Custom", "kind": "newapi", "base_url": "https://custom.example", "timezone": "UTC"}]
    assembled = build_runtime(config(tmp_path, sites_json=json.dumps(values)))
    try:
        assert any(site["key"] == "custom" for site in assembled.services.site_service.list_sites())
    finally:
        asyncio.run(assembled.stop())
    for invalid in ["invalid-json", "{}", '[{"key":"agentrouter"}]']:
        with pytest.raises(ValueError, match="SITES_JSON"):
            build_runtime(config(tmp_path, sites_json=invalid))


def test_settings_accept_db_url_alias_and_hide_secret_representations(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_URL", f"sqlite:///{tmp_path}/env.db")
    monkeypatch.setenv("ADMIN_TOKEN", "must-never-appear")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tg-must-never-appear")
    settings = WebSettings(_env_file=None)
    assert settings.db_url == f"sqlite:///{tmp_path}/env.db"
    assert "must-never-appear" not in repr(settings)
    monkeypatch.delenv("DB_URL")
    monkeypatch.setenv("CHECKIN_DATABASE_URL", f"sqlite:///{tmp_path}/legacy.db")
    assert WebSettings(_env_file=None).db_url.endswith("legacy.db")


@pytest.mark.parametrize("fields", [{"feishu_app_id": "partial"}, {"feishu_app_secret": "partial"},
    {"notify_strategy": "invalid"}, {"db_url": "postgresql://example/db"},
    {"public_base_url": "https://example.com/path"}, {"public_base_url": "https://user:private@example.com"}])
def test_invalid_runtime_configuration_rejected(tmp_path, fields):
    with pytest.raises(ValidationError) as caught:
        config(tmp_path, **fields)
    assert "input_value" not in str(caught.value)


def test_secure_csrf_cookie_and_public_origin_behind_proxy(tmp_path):
    with TestClient(create_app(config(tmp_path, public_base_url="https://admin.example", background_tasks_enabled=False))) as client:
        headers = {"X-Admin-Token": "lifecycle-private-token"}
        response = client.get("https://admin.example/accounts", headers=headers)
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]
        assert "SameSite=strict" in response.headers["set-cookie"]
        token = client.cookies["checkin_csrf"]
        response = client.post("https://admin.example/binding/generate", data={"platform": "telegram", "user_id": "123"},
                               headers={**headers, "X-CSRF-Token": token, "Origin": "https://admin.example:443", "HX-Request": "true"})
        assert response.status_code == 200


def test_online_database_backup_includes_committed_wal_and_refuses_overwrite(tmp_path):
    from deploy.backup import backup

    source = tmp_path / "source.db"
    target = tmp_path / "backups" / "snapshot.db"
    with sqlite3.connect(source) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("CREATE TABLE evidence (value TEXT)")
        writer.execute("INSERT INTO evidence VALUES ('committed-in-wal')")
        writer.commit()
        assert backup(source, target) == target
        with sqlite3.connect(target) as snapshot:
            assert snapshot.execute("SELECT value FROM evidence").fetchone()[0] == "committed-in-wal"
            assert snapshot.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        with pytest.raises(FileExistsError):
            backup(source, target)
        with pytest.raises(ValueError, match="differ"):
            backup(source, source)
