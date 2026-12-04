"""Runtime seed identity is immutable across Web rename/delete and restarts."""
import json

import pytest
from sqlmodel import Session, select

from checkin_app.core.notifications import NOTIFICATION_SEED_KEYS, NotificationService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AppSettingModel, NotifyChannelModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.web.runtime import _configure_notifications
from checkin_app.web.settings import WebSettings

KINDS = ("feishu_hook", "feishu_app", "telegram")


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "seeds.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "seeds.key")
    defaults = {"_env_file": None, "admin_token": "private-seed-test-admin-token-long-enough"}
    configured = WebSettings(**defaults, feishu_app_id="cli_seed", feishu_app_secret="private-feishu-seed",
                             feishu_chat_id="oc_seed", telegram_bot_token="private-telegram-seed",
                             telegram_chat_id="123", telegram_proxy_url="http://user:private-proxy@proxy.example:8080",
                             feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/private-hook-seed",
                             notify_strategy="always")
    yield factory, box, NotificationService(factory, box), configured, WebSettings(**defaults)
    engine.dispose()


def seed_key(kind):
    key = "notification_seed:env:" + kind
    assert key in NOTIFICATION_SEED_KEYS
    return key


def target(env, kind):
    return next(channel for channel in env[2].list_channels() if channel["kind"] == kind)


@pytest.mark.parametrize("kind", KINDS)
def test_env_seed_tracks_web_renamed_channel_without_recreating_or_overwriting(env, kind):
    factory, box, service, configured, empty = env
    _configure_notifications(configured, factory, box)
    original = target(env, kind)
    saved = service.update_channel(original["id"], name="Web 已改名", enabled=False,
                                   strategy="fail_only", expected_revision=original["revision"])
    for settings in (configured, empty, configured):
        _configure_notifications(settings, factory, box)
        assert len(service.list_channels()) == 3
        assert service.get_channel(saved["id"]) == saved
    with factory() as session:
        seed = session.get(AppSettingModel, seed_key(kind))
        assert seed.value == {"channel_id": saved["id"], "suppressed": False}
        assert seed.secret_cipher is None
        assert "private" not in json.dumps(seed.value)


@pytest.mark.parametrize("kind", KINDS)
def test_web_delete_tombstones_environment_seed_even_when_env_is_still_present(env, kind):
    factory, box, service, configured, empty = env
    _configure_notifications(configured, factory, box)
    channel = target(env, kind)
    renamed = service.update_channel(channel["id"], name="重命名后删除", expected_revision=channel["revision"])
    service.delete_channel(renamed["id"], expected_revision=renamed["revision"])
    for settings in (configured, empty, configured):
        _configure_notifications(settings, factory, box)
        assert all(item["kind"] != kind for item in service.list_channels())
        assert len(service.list_channels()) == 2
    with factory() as session:
        assert session.get(AppSettingModel, seed_key(kind)).value == {"channel_id": None, "suppressed": True}


@pytest.mark.parametrize("kind", KINDS)
def test_legacy_disabled_env_seed_is_adopted_before_web_deletion_without_env(env, kind):
    factory, box, service, configured, empty = env
    with factory() as session:
        channel = NotifyChannelModel(name="env:" + kind, kind=kind, enabled=False, strategy="fail_only",
                                     secret_cipher=box.encrypt({"unused": "private-legacy-secret"}))
        session.add(channel)
        session.commit()
    _configure_notifications(empty, factory, box)
    view = service.list_channels()[0]
    with factory() as session:
        assert session.get(AppSettingModel, seed_key(kind)).value["channel_id"] == view["id"]
    service.delete_channel(view["id"], expected_revision=view["revision"])
    _configure_notifications(configured, factory, box)
    assert all(item["kind"] != kind for item in service.list_channels())


def test_missing_seed_target_is_suppressed_instead_of_silently_resurrected(env):
    factory, box, service, configured, empty = env
    _configure_notifications(configured, factory, box)
    channel = target(env, "telegram")
    with factory() as session:
        session.delete(session.get(NotifyChannelModel, channel["id"]))
        session.commit()
    _configure_notifications(configured, factory, box)
    assert all(item["kind"] != "telegram" for item in service.list_channels())
    with factory() as session:
        assert session.get(AppSettingModel, seed_key("telegram")).value == {"channel_id": None, "suppressed": True}


def test_default_policy_does_not_rewrite_legacy_env_policy_but_explicit_setting_does(env):
    factory, box, service, configured, empty = env
    values = {"_env_file": None, "admin_token": "private-seed-test-admin-token-long-enough",
              "telegram_bot_token": "private-telegram-seed", "telegram_chat_id": "123"}
    default_settings = WebSettings(**values)
    assert "notify_strategy" not in default_settings.model_fields_set
    with factory() as session:
        session.add(NotifyChannelModel(name="env:telegram", kind="telegram", strategy="fail_only",
                                       config={"chat_id": "123"}, secret_cipher=box.encrypt({"token": "private-telegram-seed"})))
        session.commit()
    _configure_notifications(default_settings, factory, box)
    assert service.list_channels()[0]["strategy"] == "fail_only"
    explicit_settings = WebSettings(**values, notify_strategy="always")
    _configure_notifications(explicit_settings, factory, box)
    assert service.list_channels()[0]["strategy"] == "always"


@pytest.mark.parametrize("metadata", [None, {}, {"channel_id": True, "suppressed": False},
                                      {"channel_id": "1", "suppressed": False},
                                      {"channel_id": 1, "suppressed": "false"}])
def test_invalid_seed_metadata_fails_closed_and_does_not_create_duplicates(env, metadata):
    factory, box, service, configured, empty = env
    with factory() as session:
        session.add(AppSettingModel(key=seed_key("telegram"), value=metadata))
        session.commit()
    _configure_notifications(configured, factory, box)
    assert all(item["kind"] != "telegram" for item in service.list_channels())
    with factory() as session:
        settings = session.exec(select(AppSettingModel)).all()
        assert all(row.secret_cipher is None for row in settings)
