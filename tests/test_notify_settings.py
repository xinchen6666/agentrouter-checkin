"""Encrypted settings, compare-and-swap editing and explicit one-shot tests."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from sqlmodel import Session, select

from checkin_app.core.notifications import NOTIFICATION_SEED_KEYS, NotificationService, validate_webhook_url
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, AppSettingModel, NotificationOutboxModel, NotifyChannelModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.notify._http import DeliveryError, JsonSender
from checkin_app.notify.dispatcher import NotificationDispatcher
from checkin_app.notify.feishu_app import FeishuAppSender
from checkin_app.notify.feishu_hook import FeishuWebhookSender
from checkin_app.notify.telegram import TelegramBot
from checkin_app.web.settings import WebSettings


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "settings.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "settings.key")
    clock = lambda: datetime(2026, 11, 29, 4, tzinfo=UTC)
    service = NotificationService(factory, box, clock=clock)
    yield factory, box, service, clock
    engine.dispose()


def telegram(env, **fields):
    return env[2].create_channel(kind="telegram", name="TG channel", chat_id="123",
                                 token="private-telegram-token", **fields)


def test_new_default_policy_and_encrypted_public_projection(env):
    proxy = "socks5://proxy-user:proxy-private-pass@proxy.example:1080"
    view = telegram(env, proxy_url=proxy)
    assert view["strategy"] == "always" and view["managed_by"] == "web"
    assert view["has_secret"] == {"token": True, "proxy_url": True}
    assert view["proxy_url"] == "socks5://proxy.example:1080"
    assert view["config"] == {"chat_id": "123"}
    assert env[2].get_channel(view["id"]) == env[2].list_channels()[0]
    serialized = json.dumps(view)
    assert "private-telegram-token" not in serialized and "proxy-user" not in serialized
    with env[0]() as session:
        model = session.get(NotifyChannelModel, view["id"])
        assert env[1].decrypt(model.secret_cipher) == {"token": "private-telegram-token", "proxy_url": proxy}
        assert b"private-telegram-token" not in model.secret_cipher
        assert "proxy" not in json.dumps(model.config)


def test_blank_secrets_preserve_policy_switch_and_explicit_clear(env):
    view = telegram(env, proxy_url="http://user:private-pass@proxy.example:8080", strategy="fail_only")
    changed = env[2].update_channel(view["id"], token="", proxy_url="", strategy="on_change", expected_revision=view["revision"])
    assert changed["strategy"] == "on_change" and changed["has_secret"]["token"]
    assert changed["proxy_url"] == "http://proxy.example:8080"
    cleared = env[2].update_channel(view["id"], clear_fields=["proxy_url"])
    assert cleared["proxy_url"] is None and not cleared["has_secret"]["proxy_url"]
    with pytest.raises(ValueError, match="requires credentials"):
        env[2].update_channel(view["id"], clear_fields=["token"])
    assert env[2].get_channel(view["id"])["has_secret"]["token"]
    disabled = env[2].update_channel(view["id"], enabled=False, clear_fields=["token"])
    assert not disabled["enabled"] and not disabled["has_secret"]["token"]
    with pytest.raises(ValueError):
        env[2].update_channel(view["id"], enabled=True)


def test_stale_form_revision_never_overwrites_newer_settings(env):
    view = telegram(env)
    newer = env[2].update_channel(view["id"], chat_id="456", expected_revision=view["revision"])
    with pytest.raises(ValueError, match="changed"):
        env[2].update_channel(view["id"], chat_id="old", token="replaced-private-token", expected_revision=view["revision"])
    assert env[2].get_channel(view["id"]) == newer
    with pytest.raises(ValueError, match="changed"):
        env[2].delete_channel(view["id"], expected_revision=view["revision"])


@pytest.mark.parametrize("values", [
    {"kind": "arbitrary"}, {"strategy": "invalid"}, {"enabled": "true"},
    {"token": "token/../../private"}, {"proxy_url": "http://user:private-pass@host/path"},
    {"clear_fields": ["app_secret"]}, {"clear_fields": ["token"], "token": "replacement"},
    {"config": {"secret": "private"}}, {"name": "env:telegram"}, {"name": "line\nprivate"},
    {"chat_id": "https://private.example/token"}, {"chat_id": "private-token"}, {"expected_revision": "旧表单"},
])
def test_invalid_updates_are_atomic_and_errors_do_not_echo_credentials(env, values):
    view = telegram(env)
    with pytest.raises(ValueError) as error:
        env[2].update_channel(view["id"], **values)
    assert "private-pass" not in str(error.value)
    assert env[2].get_channel(view["id"]) == view


@pytest.mark.parametrize("url", [
    "http://open.feishu.cn/open-apis/bot/v2/hook/private-hook",
    "https://open.feishu.cn.evil.test/open-apis/bot/v2/hook/private-hook",
    "https://localhost/private-hook", "https://127.0.0.1/private-hook",
    "https://user:private-pass@open.feishu.cn/open-apis/bot/v2/hook/private-hook",
    "https://open.feishu.cn/open-apis/bot/v2/hook/private-hook?token=private",
    "https://open.feishu.cn:8443/open-apis/bot/v2/hook/private-hook",
    "https://open.feishu.cn/open-apis/bot/v2/hook/private-hook#fragment",
    "https://open.feishu.cn/another/private-hook",
])
def test_webhook_is_not_an_arbitrary_credential_endpoint(env, url):
    with pytest.raises(ValueError) as error:
        env[2].create_channel(kind="feishu_hook", webhook_url=url)
    assert "private-hook" not in str(error.value) and "private-pass" not in str(error.value)
    assert env[2].list_channels() == []


def test_feishu_credentials_stay_encrypted_and_targets_are_exclusive(env):
    hook = "https://open.feishu.cn/open-apis/bot/v2/hook/private-hook-id"
    assert validate_webhook_url(hook) == hook
    assert validate_webhook_url(hook.replace("open.feishu.cn", "open.larksuite.com"))
    webhook = env[2].create_channel(kind="feishu_hook", webhook_url=hook, secret=" signing-secret ")
    app = env[2].create_channel(kind="feishu_app", app_id="cli_test", app_secret="private-app-secret", chat_id="oc_test")
    with env[0]() as session:
        assert env[1].decrypt(session.get(NotifyChannelModel, webhook["id"]).secret_cipher)["secret"] == " signing-secret "
    with pytest.raises(ValueError, match="one Feishu"):
        env[2].update_channel(app["id"], open_id="ou_test")
    changed = env[2].update_channel(app["id"], chat_id="", open_id="ou_test")
    assert changed["config"] == {"app_id": "cli_test", "open_id": "ou_test"}
    assert "private-hook-id" not in json.dumps(env[2].list_channels())


def test_adopting_environment_channel_preserves_name_and_marks_web_owned(env):
    with env[0]() as session:
        model = NotifyChannelModel(name="env:telegram", kind="telegram", strategy="fail_only",
                                   config={"chat_id": "123"}, secret_cipher=env[1].encrypt({"token": "old-token"}))
        session.add(model)
        session.commit()
    view = env[2].update_channel(model.id, name="env:telegram", strategy="always")
    assert view["managed_by"] == "web" and view["name"] == "env:telegram"


def test_deleting_channel_terminates_pending_rows_instead_of_reassigning(env):
    channel = telegram(env)
    with env[0]() as session:
        account = AccountModel(name="sample", site_key="agentrouter", secret_cipher=b"unused")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="success")
        session.add(run)
        session.flush()
        row = NotificationOutboxModel(run_id=run.id, channel_id=channel["id"], channel_kind="telegram")
        session.add(row)
        session.commit()
    env[2].delete_channel(channel["id"])
    with env[0]() as session:
        deleted = session.get(NotificationOutboxModel, row.id)
        assert deleted.channel_id is None and deleted.status == "failed"
        assert deleted.last_error == "channel_deleted"
        assert session.get(NotifyChannelModel, channel["id"]) is None
        assert session.get(RunLogModel, run.id) is not None


def test_startup_seed_key_whitelist_matches_runtime_contract():
    assert NOTIFICATION_SEED_KEYS == {
        "notification_seed:env:feishu_hook", "notification_seed:env:feishu_app", "notification_seed:env:telegram",
    }


@pytest.mark.parametrize("kind", ["telegram", "feishu_hook", "feishu_app"])
def test_deleting_renamed_channel_tombstones_immutable_environment_seed(env, kind):
    if kind == "telegram":
        channel = telegram(env)
    elif kind == "feishu_hook":
        channel = env[2].create_channel(kind=kind, webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/private-hook-id")
    else:
        channel = env[2].create_channel(kind=kind, app_id="cli_test", app_secret="private-app-secret", chat_id="oc_test")
    key = f"notification_seed:env:{kind}"
    with env[0]() as session:
        session.add(AppSettingModel(key=key, value={"channel_id": channel["id"], "suppressed": False},
                                    updated_at=datetime(2020, 1, 1, tzinfo=UTC)))
        session.commit()
        original_keys = {setting.key for setting in session.exec(select(AppSettingModel)).all()}
    renamed = env[2].update_channel(channel["id"], name="Renamed startup channel", expected_revision=channel["revision"])
    env[2].delete_channel(channel["id"], expected_revision=renamed["revision"])
    with env[0]() as session:
        seed = session.get(AppSettingModel, key)
        assert seed.value == {"channel_id": None, "suppressed": True}
        assert seed.secret_cipher is None
        assert seed.updated_at.replace(tzinfo=UTC) == env[3]()
        assert session.get(NotifyChannelModel, channel["id"]) is None
        assert {setting.key for setting in session.exec(select(AppSettingModel)).all()} == original_keys


def test_delete_only_tombstones_whitelisted_mapping_for_matching_channel(env):
    channel, other = telegram(env), telegram(env)
    values = {
        "notification_seed:env:telegram": {"channel_id": channel["id"], "suppressed": False},
        "notification_seed:env:feishu_hook": {"channel_id": other["id"], "suppressed": False},
        "notification_seed:env:feishu_app": {"channel_id": "1", "suppressed": False},
        "notification_seed:env:arbitrary": {"channel_id": channel["id"], "suppressed": False},
        "notification_seed:env:telegram:extra": {"channel_id": channel["id"], "suppressed": False},
        "unrelated-app-setting": {"channel_id": channel["id"], "setting": "untouched"},
    }
    encrypted = env[1].encrypt({"private": "unrelated-credentials"})
    with env[0]() as session:
        for key, value in values.items():
            session.add(AppSettingModel(key=key, value=value, secret_cipher=encrypted if key == "unrelated-app-setting" else None))
        session.commit()
        original_keys = {setting.key for setting in session.exec(select(AppSettingModel)).all()}
    env[2].delete_channel(channel["id"])
    with env[0]() as session:
        for key, value in values.items():
            seed = session.get(AppSettingModel, key)
            expected = {"channel_id": None, "suppressed": True} if key == "notification_seed:env:telegram" else value
            assert seed.value == expected
            assert seed.secret_cipher == (encrypted if key == "unrelated-app-setting" else None)
        assert session.get(NotifyChannelModel, other["id"]) is not None
        assert {setting.key for setting in session.exec(select(AppSettingModel)).all()} == original_keys


@pytest.mark.parametrize("mapping", [None, [], "not-a-mapping", {"channel_id": True}, {"channel_id": "1"},
                                     {"channel_id": 0}, {"channel_id": -1}, {"suppressed": True}])
def test_malformed_seed_metadata_does_not_get_rewritten_by_channel_delete(env, mapping):
    channel = telegram(env)
    assert channel["id"] == 1  # A bool would otherwise compare equal to this ID.
    with env[0]() as session:
        session.add(AppSettingModel(key="notification_seed:env:telegram", value=mapping))
        session.commit()
    env[2].delete_channel(channel["id"])
    with env[0]() as session:
        assert session.get(AppSettingModel, "notification_seed:env:telegram").value == mapping
        assert session.get(NotifyChannelModel, channel["id"]) is None


def test_stale_delete_never_tombstones_current_startup_seed(env):
    channel = telegram(env)
    value = {"channel_id": channel["id"], "suppressed": False}
    with env[0]() as session:
        session.add(AppSettingModel(key="notification_seed:env:telegram", value=value))
        session.commit()
    changed = env[2].update_channel(channel["id"], chat_id="456", expected_revision=channel["revision"])
    with pytest.raises(ValueError, match="changed"):
        env[2].delete_channel(channel["id"], expected_revision=channel["revision"])
    with env[0]() as session:
        assert session.get(AppSettingModel, "notification_seed:env:telegram").value == value
    assert env[2].get_channel(channel["id"]) == changed


def test_delete_failure_rolls_back_seed_tombstone_and_pending_outbox(env, monkeypatch):
    channel = telegram(env)
    value = {"channel_id": channel["id"], "suppressed": False}
    with env[0]() as session:
        session.add(AppSettingModel(key="notification_seed:env:telegram", value=value))
        account = AccountModel(name="sample", site_key="agentrouter", secret_cipher=b"unused")
        session.add(account)
        session.flush()
        run = RunLogModel(account_id=account.id, site_key="agentrouter", status="success")
        session.add(run)
        session.flush()
        row = NotificationOutboxModel(run_id=run.id, channel_id=channel["id"], channel_kind="telegram")
        session.add(row)
        session.commit()
    original_delete = Session.delete

    def fail_channel_delete(session, instance):
        if isinstance(instance, NotifyChannelModel):
            raise RuntimeError("Simulated delete failure after flushing tombstone")
        return original_delete(session, instance)

    monkeypatch.setattr(Session, "delete", fail_channel_delete)
    with pytest.raises(RuntimeError, match="Simulated delete failure"):
        env[2].delete_channel(channel["id"], expected_revision=channel["revision"])
    with env[0]() as session:
        assert session.get(AppSettingModel, "notification_seed:env:telegram").value == value
        pending = session.get(NotificationOutboxModel, row.id)
        assert pending.channel_id == channel["id"] and pending.status == "pending"
        assert pending.last_error is None
        assert session.get(RunLogModel, run.id) is not None
    current = env[2].get_channel(channel["id"])
    assert {key: value for key, value in current.items() if key != "delivery"} == {
        key: value for key, value in channel.items() if key != "delivery"
    }
    assert current["delivery"]["pending"] == 1


@pytest.mark.parametrize("kind,failed_http", [("telegram", 429), ("feishu_hook", 500), ("feishu_app", 401)])
async def test_explicit_channel_test_single_message_no_retry_no_run_or_outbox(env, kind, failed_http, caplog):
    requests = []
    def handler(request):
        requests.append(request)
        if "tenant_access_token" in request.url.path:
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "private-access"})
        return httpx.Response(failed_http, json={"ok": False, "code": 99991668, "msg": "private-access"})
    if kind == "telegram":
        view = telegram(env)
    elif kind == "feishu_hook":
        view = env[2].create_channel(kind=kind, webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/private-hook-id")
    else:
        view = env[2].create_channel(kind=kind, app_id="cli_test", app_secret="private-app-secret", chat_id="oc_test")
    dispatcher = NotificationDispatcher(env[0], env[1], transport=httpx.MockTransport(handler), clock=env[3])
    env[2].dispatcher = dispatcher
    with pytest.raises(DeliveryError) as error:
        await env[2].test_channel(view["id"])
    assert "不会自动重试" in str(error.value)
    assert len([r for r in requests if "tenant_access_token" not in r.url.path]) == 1
    assert not dispatcher._senders
    assert "private-access" not in str(error.value) + caplog.text
    with env[0]() as session:
        assert session.exec(select(RunLogModel)).all() == []
        assert session.exec(select(NotificationOutboxModel)).all() == []
    await dispatcher.stop()


async def test_channel_test_success_payload_does_not_claim_signin(env):
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    view = telegram(env, enabled=False)
    dispatcher = NotificationDispatcher(env[0], env[1], transport=httpx.MockTransport(handler), clock=env[3])
    env[2].dispatcher = dispatcher
    result = await env[2].test_channel(view["id"])
    assert result["status"] == "sent" and len(requests) == 1
    assert "通知渠道测试" in requests[0]["text"] and "不执行签到" in requests[0]["text"]
    assert "签到成功" not in requests[0]["text"]
    await dispatcher.stop()


async def test_test_delivery_serializes_with_dispatcher_and_closes_single_use_sender(env):
    entered, release = asyncio.Event(), asyncio.Event()
    async def send(text):
        entered.set()
        await release.wait()
    sender = type("Sender", (), {"sendMessage": AsyncMock(side_effect=lambda chat, text: send(text)), "aclose": AsyncMock()})()
    # AsyncMock returning a coroutine is not awaited by itself: use direct async.
    async def send_message(chat, text):
        await send(text)
    sender.sendMessage = send_message
    view = telegram(env)
    dispatcher = NotificationDispatcher(env[0], env[1], sender_factory=lambda c, s: sender, clock=env[3])
    task = asyncio.create_task(dispatcher.test_channel(view["id"]))
    await asyncio.wait_for(entered.wait(), 1)
    tick = asyncio.create_task(dispatcher.tick())
    await asyncio.sleep(0)
    assert not tick.done()
    release.set()
    await asyncio.gather(task, tick)
    sender.aclose.assert_awaited_once()
    await dispatcher.stop()


async def test_sender_cache_invalidates_token_and_proxy_on_hot_update(env, monkeypatch):
    created = []
    class Sender:
        def __init__(self, token, **kwargs):
            self.token, self.options = token, kwargs
            self.aclose = AsyncMock()
            created.append(self)
    monkeypatch.setattr("checkin_app.notify.dispatcher.TelegramBot", Sender)
    view = telegram(env, proxy_url="http://user:private-pass@proxy.example:8080")
    dispatcher = NotificationDispatcher(env[0], env[1], clock=env[3])
    with env[0]() as session:
        first_channel = session.get(NotifyChannelModel, view["id"])
    first = await dispatcher._sender(first_channel)
    assert await dispatcher._sender(first_channel) is first
    assert first.options["proxy"] == "http://user:private-pass@proxy.example:8080"
    env[2].update_channel(view["id"], token="new-private-token", clear_fields=["proxy_url"])
    with env[0]() as session:
        changed_channel = session.get(NotifyChannelModel, view["id"])
    changed = await dispatcher._sender(changed_channel)
    assert changed is not first and changed.token == "new-private-token"
    assert changed.options["proxy"] is None and len(created) == 2
    first.aclose.assert_awaited_once()
    await dispatcher.stop()
    changed.aclose.assert_awaited_once()


def test_all_owned_senders_ignore_environment_proxy_and_only_tg_receives_explicit_proxy(monkeypatch):
    seen = []
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient-user:ambient-private@ambient.example:8080")
    monkeypatch.setenv("ALL_PROXY", "socks5://ambient.example:1080")
    class Client:
        def __init__(self, **kwargs):
            seen.append(kwargs)
        async def aclose(self):
            pass
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    TelegramBot("token", proxy="http://tg-user:tg-private@tg.example:8080")
    FeishuAppSender("cli_test", "secret")
    FeishuWebhookSender("https://open.feishu.cn/open-apis/bot/v2/hook/hook")
    assert all(options["trust_env"] is False and options["follow_redirects"] is False for options in seen)
    assert seen[0]["proxy"] == "http://tg-user:tg-private@tg.example:8080"
    assert seen[1]["proxy"] is None and seen[2]["proxy"] is None


def test_setting_default_and_proxy_secret_validation(monkeypatch):
    monkeypatch.setenv("TELEGRAM_PROXY_URL", "socks5h://private-user:private-pass@proxy.example:1080")
    settings = WebSettings(_env_file=None)
    assert settings.notify_strategy == "always"
    assert settings.telegram_proxy_url.get_secret_value().startswith("socks5h://private-user")
    assert "private-user" not in repr(settings) and "private-pass" not in repr(settings)
    monkeypatch.setenv("TELEGRAM_PROXY_URL", "http://private-user:private-pass@proxy.example/path")
    with pytest.raises(ValidationError) as error:
        WebSettings(_env_file=None)
    assert "private-pass" not in str(error.value)


def test_injected_client_and_proxy_refused_without_echo():
    with pytest.raises(DeliveryError) as error:
        JsonSender(client=object(), proxy="http://user:private-pass@proxy.example")
    assert "private-pass" not in str(error.value)
