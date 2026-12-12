"""Real notification forms, encrypted settings and one-shot Web delivery tests."""

import json
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from checkin_app.bot.commands import BotAdminGate
from checkin_app.core.notifications import NotificationService
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import NotificationOutboxModel, NotifyChannelModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.notify.dispatcher import NotificationDispatcher
from checkin_app.web import WebSettings, create_app
from checkin_app.web.runtime import WebServices

ADMIN = "notification-test-admin-token"
TG_TOKEN = "123456:notification-private-bot-token"
APP_SECRET = "notification-private-app-key"
HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/notification-private-hook-id"
SIGNING_SECRET = "notification-private-signing-key"
PROXY = "http://notification-proxy-user:notification-proxy-key@proxy.example:8080"


class Forms(HTMLParser):
    """Read actual browser form defaults, including repeated checked fields."""

    def __init__(self, html):
        super().__init__()
        self.forms, self.current, self.select = [], None, None
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "form":
            self.current = {"attributes": attributes, "inputs": [], "fields": []}
            self.forms.append(self.current)
        elif self.current is not None and tag == "input":
            self.current["inputs"].append(attributes)
            if "name" not in attributes or "disabled" in attributes:
                return
            kind = attributes.get("type", "text")
            if kind in {"submit", "button", "reset", "file"}:
                return
            if kind in {"checkbox", "radio"} and "checked" not in attributes:
                return
            self.current["fields"].append((attributes["name"], attributes.get("value", "")))
        elif self.current is not None and tag == "select":
            self.select = {"name": attributes.get("name"), "options": []}
        elif self.select is not None and tag == "option":
            self.select["options"].append((attributes.get("value", ""), "selected" in attributes))

    def handle_endtag(self, tag):
        if tag == "select" and self.select is not None:
            options = self.select["options"]
            if self.select["name"] and options:
                value = next((value for value, selected in options if selected), options[0][0])
                self.current["fields"].append((self.select["name"], value))
            self.select = None
        elif tag == "form":
            self.current = None


def settings_for(tmp_path, **fields):
    values = {
        "admin_token": ADMIN,
        "db_url": f"sqlite:///{tmp_path}/notification-web.db",
        "secret_key_path": tmp_path / "notification-web.key",
        "instance_lock_path": tmp_path / "notification-web.lock",
        "background_tasks_enabled": False,
        "public_base_url": None,
        "sites_json": None,
        "feishu_app_id": None,
        "feishu_app_secret": None,
        "feishu_chat_id": None,
        "feishu_open_id": None,
        "feishu_webhook_url": None,
        "feishu_webhook_secret": None,
        "telegram_bot_token": None,
        "telegram_chat_id": None,
        "telegram_proxy_url": None,
        "notify_strategy": "always",
        **fields,
    }
    return WebSettings(_env_file=None, **values)


@pytest.fixture
def web(tmp_path):
    settings = settings_for(tmp_path)
    engine = init_db(create_db_engine(settings.db_url))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(settings.secret_key_path)
    requests, delivery = [], {"error": None}

    def transport(request):
        requests.append(request)
        if "tenant_access_token" in request.url.path:
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "private-test-access", "expire": 7200})
        if delivery["error"] is not None:
            return httpx.Response(delivery["error"], json={"ok": False, "code": 99991668, "msg": APP_SECRET})
        return httpx.Response(200, json={"ok": True, "code": 0, "result": {"message_id": 1}, "data": {"message_id": "test-message"}})

    dispatcher = NotificationDispatcher(factory, box, transport=httpx.MockTransport(transport))
    notifications = NotificationService(factory, box, dispatcher)
    spy = Mock(wraps=notifications)
    spy.test_channel = AsyncMock(wraps=notifications.test_channel)
    provider = AsyncMock(side_effect=AssertionError("Notification management must not run a check-in"))
    accounts = AccountService(factory, box)
    checkins = CheckinService(factory, CheckinRunner(factory, box, run_checkin_fn=provider, site_interval=(0, 0)))
    checkin_spy = Mock(wraps=checkins)
    checkin_spy.stop = AsyncMock(wraps=checkins.stop)
    services = WebServices(accounts, checkin_spy, SiteService(factory, box), BotAdminGate(factory), spy)
    with TestClient(create_app(settings, services=services)) as client:
        client.headers["X-Admin-Token"] = ADMIN
        assert client.get("/notifications").status_code == 200
        spy.reset_mock()
        try:
            yield SimpleNamespace(client=client, service=notifications, spy=spy, factory=factory, box=box,
                                  dispatcher=dispatcher, requests=requests, delivery=delivery,
                                  checkins=checkin_spy, provider=provider, settings=settings, services=services)
        finally:
            client.portal.call(dispatcher.stop)
            provider.assert_not_awaited()
    engine.dispose()


def form_for(web, action, *, kind=None, html=None):
    html = html if html is not None else web.client.get("/notifications").text
    matches = [form for form in Forms(html).forms if form["attributes"].get("action") == action]
    if kind is not None:
        matches = [form for form in matches if dict(form["fields"]).get("kind") == kind]
    assert len(matches) == 1
    return matches[0]


def submit(web, form, changes=None, *, csrf_header=True, headers=None):
    changes = changes or {}
    fields = [(name, value) for name, value in form["fields"] if name not in changes]
    for name, value in changes.items():
        values = value if isinstance(value, list) else [value]
        fields.extend((name, str(item)) for item in values)
    request_headers = {"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded"}
    if csrf_header:
        request_headers["X-CSRF-Token"] = web.client.cookies["checkin_csrf"]
    request_headers.update(headers or {})
    return web.client.post(form["attributes"]["action"], content=urlencode(fields), headers=request_headers)


def create_channel(web, kind="telegram", **overrides):
    values = {
        "telegram": {"name": "Telegram 通知", "chat_id": "-10012345", "token": TG_TOKEN},
        "feishu_hook": {"name": "飞书群通知", "webhook_url": HOOK, "secret": SIGNING_SECRET},
        "feishu_app": {"name": "飞书应用通知", "app_id": "cli_notification_test", "app_secret": APP_SECRET, "chat_id": "oc_notification_test"},
    }[kind]
    response = submit(web, form_for(web, "/notifications", kind=kind), {**values, **overrides})
    assert response.status_code == 200, response.text
    return web.service.list_channels()[-1], response


def secrets_for(web, identifier):
    with web.factory() as session:
        channel = session.get(NotifyChannelModel, identifier)
        secrets = web.box.decrypt(channel.secret_cipher) if channel.secret_cipher else {}
        for value in secrets.values():
            if value is not None:
                assert value.encode() not in channel.secret_cipher
        serialized = json.dumps(channel.config)
        assert TG_TOKEN not in serialized and APP_SECRET not in serialized
        assert SIGNING_SECRET not in serialized and HOOK not in serialized and PROXY not in serialized
        return secrets


def assert_write_only(html):
    sensitive = {"webhook_url", "secret", "app_secret", "token", "proxy_url"}
    found = []
    for form in Forms(html).forms:
        for field in form["inputs"]:
            if field.get("name") in sensitive:
                found.append(field)
                assert field["type"] == "password"
                assert field.get("autocomplete") == "new-password"
                assert "value" not in field
    assert found
    for secret in (ADMIN, TG_TOKEN, APP_SECRET, SIGNING_SECRET, HOOK, PROXY, "notification-proxy-user", "notification-proxy-key"):
        assert secret not in html
    assert "secret_cipher" not in html


@pytest.mark.parametrize('kind', ['telegram', 'feishu_hook', 'feishu_app'])
def test_daily_report_edit_is_explicit_versioned_and_never_sends_from_form(web, kind):
    channel, _ = create_channel(web, kind)
    path = f"/notifications/{channel['id']}"
    original = form_for(web, path)
    fields = dict(original['fields'])
    assert fields['daily_mode'] == 'off' and fields['daily_time'] == '21:00'
    before = secrets_for(web, channel['id'])
    for invalid in ({'daily_time': '24:00'}, {'daily_time': '7:30'}, {'daily_mode': 'unknown'}):
        assert submit(web, original, invalid).status_code == 422
    edited = submit(web, original, {'daily_mode': 'only', 'daily_time': '20:15'})
    assert edited.status_code == 200 and '仅发日报 · 20:15 北京时间' in edited.text
    assert_write_only(edited.text)
    assert submit(web, original).status_code == 422
    form = form_for(web, path)
    assert dict(form['fields'])['daily_mode'] == 'only' and dict(form['fields'])['daily_time'] == '20:15'
    updated = submit(web, form, {'daily_mode': 'extra', 'strategy': 'fail_only'})
    assert '每日汇总 · 20:15 北京时间' in updated.text and '仅异常' in updated.text
    assert secrets_for(web, channel['id']) == before and not web.requests
    assert '后台任务已关闭' in web.client.get('/notifications').text


def test_notification_page_forms_default_to_success_push_and_use_local_assets(web):
    response = web.client.get("/notifications")
    assert response.status_code == 200 and "<html" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert "/static/htmx.min.js" in response.text and 'href="/notifications"' in response.text
    assert response.text.count('id="notification-channels"') == 1
    # The channel card states management scope; deletion persistence stays covered elsewhere.
    assert "Web 管理（重启保留）" in response.text or "暂无通知渠道" in response.text
    for kind in ("telegram", "feishu_hook", "feishu_app"):
        form = form_for(web, "/notifications", kind=kind, html=response.text)
        assert dict(form["fields"])["enabled"] == "true"
        assert dict(form["fields"])["strategy"] == "always"
        assert dict(form["fields"])["csrf_token"] == web.client.cookies["checkin_csrf"]
        assert form["attributes"]["hx-target"] == "#notification-channels"
        assert form["attributes"]["hx-swap"] == "outerHTML"
    assert "连续成功的第二天通常不推送" in response.text
    assert "不会自动重复发送" in response.text
    assert_write_only(response.text)
    assert web.requests == []


@pytest.mark.parametrize("kind", ["telegram", "feishu_hook", "feishu_app"])
def test_create_real_form_encrypts_credentials_and_fragment_never_echoes(web, kind):
    channel, response = create_channel(web, kind)
    assert "已加密保存" in response.text and "无需重启" in response.text
    assert "<html" not in response.text and response.text.count('id="notification-channels"') == 1
    assert channel["strategy"] == "always" and channel["managed_by"] == "web"
    saved = secrets_for(web, channel["id"])
    expected = {"telegram": {"token": TG_TOKEN}, "feishu_hook": {"webhook_url": HOOK, "secret": SIGNING_SECRET}, "feishu_app": {"app_secret": APP_SECRET}}[kind]
    assert saved == expected
    assert_write_only(response.text)
    page = web.client.get("/notifications")
    fragment = web.client.get("/notifications", headers={"HX-Request": "true"})
    assert fragment.status_code == 200 and "<html" not in fragment.text
    assert "添加通知渠道" not in fragment.text
    assert_write_only(page.text)
    assert_write_only(fragment.text)
    for form in Forms(fragment.text).forms:
        assert form["attributes"]["hx-target"] == "#notification-channels"
        assert form["attributes"]["hx-swap"] == "outerHTML"
    assert web.requests == []


@pytest.mark.parametrize("strategy", ["always", "fail_only", "on_change"])
def test_strategy_changes_from_actual_editor_preserve_blank_secrets_and_proxy(web, strategy):
    channel, _ = create_channel(web, proxy_url=PROXY)
    form = form_for(web, f"/notifications/{channel['id']}")
    assert dict(form["fields"])["token"] == "" and dict(form["fields"])["proxy_url"] == ""
    response = submit(web, form, {"strategy": strategy, "chat_id": "@notification_test"})
    assert response.status_code == 200 and "设置已更新" in response.text
    current = web.service.get_channel(channel["id"])
    assert current["strategy"] == strategy and current["config"]["chat_id"] == "@notification_test"
    assert current["proxy_url"] == "http://proxy.example:8080"
    assert secrets_for(web, channel["id"]) == {"token": TG_TOKEN, "proxy_url": PROXY}
    updated = form_for(web, f"/notifications/{channel['id']}", html=response.text)
    assert dict(updated["fields"])["strategy"] == strategy
    assert_write_only(response.text)
    assert web.requests == []


def test_repeated_clear_checkboxes_are_parsed_and_required_secrets_require_disable(web):
    channel, _ = create_channel(web, proxy_url=PROXY)
    editor = form_for(web, f"/notifications/{channel['id']}")
    assert {field["value"] for field in editor["inputs"] if field.get("name") == "clear_fields"} == {"token", "proxy_url"}
    assert not any(name == "clear_fields" for name, _ in editor["fields"])
    rejected = submit(web, editor, {"clear_fields": ["token", "proxy_url"]})
    assert rejected.status_code == 422 and rejected.headers["hx-retarget"] == "#flash"
    assert web.service.get_channel(channel["id"]) == channel
    cleared = submit(web, editor, {"enabled": "false", "clear_fields": ["token", "proxy_url"]})
    assert cleared.status_code == 200
    current = web.service.get_channel(channel["id"])
    assert not current["enabled"] and current["proxy_url"] is None
    assert current["has_secret"] == {"token": False, "proxy_url": False}
    assert secrets_for(web, channel["id"]) == {}
    assert_write_only(cleared.text)
    cannot_enable = submit(web, form_for(web, f"/notifications/{channel['id']}"), {"enabled": "true"})
    assert cannot_enable.status_code == 422 and not web.service.get_channel(channel["id"])["enabled"]


@pytest.mark.parametrize("kind", ["telegram", "feishu_hook", "feishu_app"])
def test_disabled_draft_can_be_saved_without_credentials(web, kind):
    form = form_for(web, "/notifications", kind=kind)
    response = submit(web, form, {"name": f"Draft {kind}", "enabled": "false"})
    assert response.status_code == 200
    channel = web.service.list_channels()[0]
    assert not channel["enabled"] and not any(channel["has_secret"].values())
    assert secrets_for(web, channel["id"]) == {}


def test_feishu_card_and_target_switch_use_public_fields_only(web):
    channel, _ = create_channel(web, "feishu_app", message_type="interactive")
    form = form_for(web, f"/notifications/{channel['id']}")
    assert dict(form["fields"])["message_type"] == "interactive"
    rejected = submit(web, form, {"open_id": "ou_notification_test"})
    assert rejected.status_code == 422 and web.service.get_channel(channel["id"]) == channel
    response = submit(web, form, {"chat_id": "", "open_id": "ou_notification_test", "message_type": "text"})
    assert response.status_code == 200
    current = web.service.get_channel(channel["id"])
    assert current["config"] == {"app_id": "cli_notification_test", "open_id": "ou_notification_test", "message_type": "text"}
    assert secrets_for(web, channel["id"]) == {"app_secret": APP_SECRET}
    assert_write_only(response.text)


def test_existing_feishu_app_card_default_is_preserved_by_strategy_only_form_update(web):
    channel = web.service.create_channel(kind="feishu_app", name="Existing Feishu app", app_id="cli_notification_test",
                                         app_secret=APP_SECRET, chat_id="oc_notification_test")
    assert "message_type" not in channel["config"]
    form = form_for(web, f"/notifications/{channel['id']}")
    assert dict(form["fields"])["message_type"] == "interactive"
    response = submit(web, form, {"strategy": "fail_only"})
    assert response.status_code == 200
    assert web.service.get_channel(channel["id"])["config"]["message_type"] == "interactive"
    assert_write_only(response.text)
    assert web.requests == []


def test_unreadable_ciphertext_is_visible_as_repair_needed_and_never_overwritten(web):
    channel, _ = create_channel(web)
    corrupt = b"notification-private-unreadable-ciphertext"
    with web.factory() as session:
        model = session.get(NotifyChannelModel, channel["id"])
        model.secret_cipher = corrupt
        session.add(model)
        session.commit()
    page = web.client.get("/notifications")
    assert page.status_code == 200 and "配置密文无法读取" in page.text
    assert "不要重新生成或替换主密钥" in page.text
    assert corrupt.decode() not in page.text
    assert_write_only(page.text)
    form = form_for(web, f"/notifications/{channel['id']}", html=page.text)
    response = submit(web, form, {"token": "replacement-private-token"})
    assert response.status_code == 422 and "replacement-private-token" not in response.text
    with web.factory() as session:
        assert session.get(NotifyChannelModel, channel["id"]).secret_cipher == corrupt
    assert web.requests == []


def test_names_are_escaped_and_no_get_reruns_tests_or_mutations(web):
    name = '<script>alert("notification")</script>'
    channel, response = create_channel(web, name=name)
    assert name not in response.text and "&lt;script&gt;" in response.text
    assert dict(form_for(web, f"/notifications/{channel['id']}", html=response.text)["fields"])["name"] == name
    web.spy.reset_mock()
    for headers in ({}, {"HX-Request": "true"}):
        page = web.client.get("/notifications", headers=headers)
        assert page.status_code == 200 and name not in page.text
        assert_write_only(page.text)
    assert web.spy.mock_calls == [(("list_channels"), (), {}), (("get_delivery_summary"), (), {})] * 2
    web.spy.test_channel.assert_not_awaited()
    assert web.requests == []


@pytest.mark.parametrize("revision", [None, "", "old", "A" * 64, "0" * 63, "0" * 65, "旧" * 64])
def test_update_and_delete_require_valid_revision_before_mutation(web, revision):
    channel, _ = create_channel(web)
    for action in (f"/notifications/{channel['id']}", f"/notifications/{channel['id']}/delete"):
        form = form_for(web, action)
        if revision is None:
            form["fields"] = [(name, value) for name, value in form["fields"] if name != "expected_revision"]
            changes = {}
        else:
            changes = {"expected_revision": revision}
        response = submit(web, form, changes)
        assert response.status_code == 422
        assert response.headers["hx-retarget"] == "#flash"
        assert web.service.get_channel(channel["id"]) == channel
    assert_write_only(web.client.get("/notifications").text)


def test_stale_update_and_delete_forms_cannot_overwrite_or_remove_newer_channel(web):
    channel, _ = create_channel(web)
    old_html = web.client.get("/notifications").text
    old_update = form_for(web, f"/notifications/{channel['id']}", html=old_html)
    old_delete = form_for(web, f"/notifications/{channel['id']}/delete", html=old_html)
    assert submit(web, old_update, {"strategy": "fail_only", "chat_id": "54321"}).status_code == 200
    current = web.service.get_channel(channel["id"])
    assert current["revision"] != channel["revision"]
    for form, values in ((old_update, {"token": "replacement-private-token", "strategy": "always"}), (old_delete, {})):
        response = submit(web, form, values)
        assert response.status_code == 422 and "replacement-private-token" not in response.text
        assert web.service.get_channel(channel["id"]) == current
    fresh_delete = form_for(web, f"/notifications/{channel['id']}/delete")
    deleted = submit(web, fresh_delete)
    assert deleted.status_code == 200 and "已删除" in deleted.text
    assert "不会自动转投" in deleted.text and web.service.list_channels() == []
    assert web.requests == []


@pytest.mark.parametrize("method,path", [("GET", "/notifications"), ("POST", "/notifications"), ("POST", "/notifications/1"), ("POST", "/notifications/1/test"), ("POST", "/notifications/1/delete")])
def test_all_notification_routes_authenticate_before_parsing_or_calling_service(web, method, path):
    response = web.client.request(method, path, headers={"X-Admin-Token": "wrong"}, content=TG_TOKEN)
    assert response.status_code == 401
    assert TG_TOKEN not in response.text and ADMIN not in response.text
    assert not web.spy.mock_calls and web.requests == []


@pytest.mark.parametrize("path", ["/notifications", "/notifications/1", "/notifications/1/test", "/notifications/1/delete"])
@pytest.mark.parametrize("guard", ["missing", "forged", "origin", "cross-site"])
def test_notification_mutations_require_csrf_and_same_origin(web, path, guard):
    fields = {"name": "protected", "kind": "telegram", "chat_id": "123", "token": TG_TOKEN, "expected_revision": "0" * 64}
    headers = {"HX-Request": "true"}
    if guard != "missing":
        headers["X-CSRF-Token"] = "forged" if guard == "forged" else web.client.cookies["checkin_csrf"]
    if guard == "origin":
        headers["Origin"] = "https://evil.example"
    elif guard == "cross-site":
        headers["Sec-Fetch-Site"] = "cross-site"
    response = web.client.post(path, data=fields, headers=headers)
    assert response.status_code == 403 and response.headers["hx-retarget"] == "#flash"
    assert TG_TOKEN not in response.text and not web.spy.mock_calls
    assert web.service.list_channels() == [] and web.requests == []


def test_actual_form_csrf_works_without_javascript_and_forged_cookie_fails(web):
    form = form_for(web, "/notifications", kind="telegram")
    response = submit(web, form, {"name": "native form", "chat_id": "123", "token": TG_TOKEN}, csrf_header=False,
                      headers={"Origin": "http://testserver:80"})
    assert response.status_code == 200
    channel = web.service.list_channels()[0]
    editor = form_for(web, f"/notifications/{channel['id']}")
    web.spy.reset_mock()
    web.client.cookies.clear()
    web.client.cookies.set("checkin_csrf", "attacker-controlled")
    rejected = submit(web, editor, {"csrf_token": "attacker-controlled"}, csrf_header=False)
    assert rejected.status_code == 403 and not web.spy.mock_calls
    assert web.service.get_channel(channel["id"]) == channel


@pytest.mark.parametrize("fields", [
    {"kind": "private-invalid-kind"}, {"strategy": "private-invalid-policy"}, {"enabled": "yes"},
    {"token": "https://private.example/secret"}, {"proxy_url": PROXY + "/private"},
    {"clear_fields": ["app_secret"]}, {"clear_fields": ["private-unknown-field"]},
    {"name": "env:telegram"}, {"chat_id": "private-invalid-target"}, {"message_type": "private-invalid-type"},
])
def test_invalid_form_errors_are_atomic_and_never_echo_submitted_secrets(web, fields):
    form = form_for(web, "/notifications", kind="telegram")
    response = submit(web, form, {"name": "invalid", "chat_id": "123", "token": TG_TOKEN, **fields})
    assert response.status_code == 422 and response.headers["hx-retarget"] == "#flash"
    assert TG_TOKEN not in response.text and PROXY not in response.text
    assert "private-invalid" not in response.text and "private-unknown" not in response.text
    assert web.service.list_channels() == [] and web.requests == []


def test_non_official_webhook_is_rejected_without_echo_or_any_network(web):
    response = submit(web, form_for(web, "/notifications", kind="feishu_hook"),
                      {"name": "bad hook", "webhook_url": "https://localhost/notification-private-hook-id", "secret": SIGNING_SECRET})
    assert response.status_code == 422
    assert SIGNING_SECRET not in response.text and "notification-private-hook-id" not in response.text
    assert web.service.list_channels() == [] and web.requests == []


@pytest.mark.parametrize("kind", ["telegram", "feishu_hook", "feishu_app"])
@pytest.mark.parametrize("failed_http", [None, 429, 500])
def test_web_test_delivery_is_single_send_no_checkin_no_outbox_and_no_secret_echo(web, kind, failed_http):
    channel, _ = create_channel(web, kind, enabled="false")
    before = web.service.get_channel(channel["id"])
    web.delivery["error"] = failed_http
    form = form_for(web, f"/notifications/{channel['id']}/test")
    response = submit(web, form)
    assert response.status_code == (200 if failed_http is None else 503)
    sends = [request for request in web.requests if "tenant_access_token" not in request.url.path]
    assert len(sends) == 1
    payload = json.loads(sends[0].content)
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "通知渠道测试" in serialized and "不执行签到" in serialized
    assert "签到成功" not in serialized
    assert APP_SECRET not in response.text and TG_TOKEN not in response.text and HOOK not in response.text
    assert "private-test-access" not in response.text
    if failed_http is None:
        assert "测试通知已发送" in response.text
        assert_write_only(response.text)
    else:
        assert response.headers["hx-retarget"] == "#flash"
        assert "不会自动重试" in response.text and "目标会话" in response.text
        assert "请稍后重试" not in response.text
    assert web.service.get_channel(channel["id"]) == before
    with web.factory() as session:
        assert session.exec(select(RunLogModel)).all() == []
        assert session.exec(select(NotificationOutboxModel)).all() == []
    assert web.dispatcher._senders == {}
    web.spy.test_channel.assert_awaited_once_with(channel["id"])
    web.provider.assert_not_awaited()
    assert not web.checkins.trigger_checkin.called
    assert not web.checkins.submit_batch.called
    # Refreshing either representation is an observer, not a test retry.
    web.client.get("/notifications")
    web.client.get("/notifications", headers={"HX-Request": "true"})
    assert len([request for request in web.requests if "tenant_access_token" not in request.url.path]) == 1


def test_missing_notification_channel_is_safe_404_and_never_sends(web):
    response = web.client.post("/notifications/999/test", headers={"HX-Request": "true", "X-CSRF-Token": web.client.cookies["checkin_csrf"]})
    assert response.status_code == 404 and response.headers["hx-retarget"] == "#flash"
    assert web.requests == []


def test_missing_notification_service_fails_closed_with_503(web):
    web.services.notification_service = None
    response = web.client.get("/notifications")
    assert response.status_code == 503 and "尚未就绪" in response.text
    assert web.requests == []


def test_web_managed_environment_channel_survives_runtime_restarts_and_env_removal(tmp_path, monkeypatch):
    polling = []

    class Poller:
        def __init__(self, token, router, **options):
            polling.append((token, options.get("proxy")))

        async def stop(self):
            pass

    monkeypatch.setattr("checkin_app.web.runtime.TelegramPollService", Poller)
    seeded = settings_for(tmp_path, telegram_bot_token="environment-private-token", telegram_chat_id="123",
                          telegram_proxy_url=PROXY, notify_strategy="fail_only")
    with TestClient(create_app(seeded)) as client:
        client.headers["X-Admin-Token"] = ADMIN
        page = client.get("/notifications")
        assert page.status_code == 200 and "启动配置" in page.text
        runtime = client.app.state.runtime
        view = runtime.services.notification_service.list_channels()[0]
        assert view["name"] == "env:telegram" and view["strategy"] == "fail_only"
        editor = form_for(SimpleNamespace(client=client), f"/notifications/{view['id']}", html=page.text)
        response = submit(SimpleNamespace(client=client), editor, {"enabled": "false", "strategy": "always", "token": TG_TOKEN,
                                                                 "chat_id": "456", "clear_fields": ["proxy_url"]})
        assert response.status_code == 200
        saved = runtime.services.notification_service.get_channel(view["id"])
        assert saved["managed_by"] == "web" and not saved["enabled"] and saved["proxy_url"] is None
        assert_write_only(response.text)
    for settings in (seeded, settings_for(tmp_path)):
        with TestClient(create_app(settings)) as client:
            client.headers["X-Admin-Token"] = ADMIN
            assert client.get("/notifications").status_code == 200
            runtime = client.app.state.runtime
            assert runtime.services.notification_service.get_channel(view["id"]) == saved
            with Session(runtime.engine) as session:
                model = session.get(NotifyChannelModel, view["id"])
                assert runtime.services.notification_service.secret_box.decrypt(model.secret_cipher) == {"token": TG_TOKEN}
    # Editing the notification token/proxy cannot silently alter Bot login identity.
    assert polling == [("environment-private-token", PROXY), ("environment-private-token", PROXY)]
