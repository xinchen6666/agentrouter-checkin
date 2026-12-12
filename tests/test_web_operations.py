"""Offline regression for asynchronous acceptance and operational read-only views."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from sqlmodel import select

import checkin_app.web as web_package
from checkin_app.core.errors import SafeUserError
from checkin_app.core.notifications import NotificationService
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, VerificationEvidence
from test_web_notifications import Forms
from test_web_routes import PRIVATE, add, post, web  # noqa: F401 -- shared isolated service fixture


def wait_for(web, response):
    return web.client.portal.call(web.checkins.wait_batch, response.headers["location"].split("/")[-1])


def test_single_acceptance_is_async_and_reposts_and_gets_never_dispatch(web):
    async def gates():
        return asyncio.Event(), asyncio.Event()

    entered, release = web.client.portal.call(gates)

    async def provider(*args, **kwargs):
        entered.set()
        await release.wait()
        return CheckinOutcome(CheckinStatus.SUCCESS, "confirmed " + PRIVATE,
                              verification=VerificationEvidence(reward_confirmed=0))

    web.provider.side_effect = provider
    identifier = add(web)["id"]
    path = f"/accounts/{identifier}/trigger"
    operation = "single-account-explicit-request-123"
    response = post(web, path, {"request_id": operation})
    # Provider is blocked indefinitely: synchronous execution could not return.
    assert response.status_code == 202 and "单账号签到已受理" in response.text
    assert 'hx-get="/batches/' in response.text and "every 2s" in response.text
    web.client.portal.call(entered.wait)
    repeated = post(web, path, {"request_id": operation})
    assert repeated.headers["location"] == response.headers["location"]
    for _ in range(3):
        observed = web.client.get(response.headers["location"])
        assert observed.status_code == 200 and PRIVATE not in observed.text
    assert web.provider.await_count == 1
    web.checkin_spy.trigger_checkin.assert_not_awaited()
    conflict = post(web, "/accounts/trigger-all", {"request_id": operation})
    assert conflict.status_code == 422 and "其他请求" in conflict.text
    missing = web.client.post(path, headers={"HX-Request": "true", "X-CSRF-Token": web.client.cookies["checkin_csrf"]})
    assert missing.status_code == 422 and "不要盲目" in missing.text
    assert web.client.get(path).status_code == 405

    async def finish():
        release.set()
        return await web.checkins.wait_batch(response.headers["location"].split("/")[-1])

    final = web.client.portal.call(finish)
    assert final["status"] == "completed" and final["reward_known"] == 1
    assert final["reward"] == 0 and final["reward_unknown"] == 0
    assert "确认奖励：$0.00" in web.client.get(response.headers["location"]).text
    assert post(web, path, {"request_id": operation}).headers["location"] == response.headers["location"]
    assert web.provider.await_count == 1
    web.checkin_spy.list_batches.reset_mock()
    row = web.client.get("/accounts").text
    web.checkin_spy.list_batches.assert_called_once_with(limit=1)
    assert final["id"] in row
    assert 'hx-trigger="load, click"' not in row
    assert 'hx-trigger="load, click"' in web.client.get(response.headers["location"]).text
    assert 'load delay:' not in response.text
    assert 'data-batch-submit' in row and 'name="request_id"' in row and 'hx-target="#batch-progress"' in row


@pytest.mark.parametrize("mode,feedback", [("account", "已暂停"), ("site", "站点已停用"), ("hold", "需人工处理")])
def test_single_paused_or_held_account_is_truthful_and_does_not_call_provider(web, mode, feedback):
    identifier = add(web)["id"]
    with web.factory() as session:
        if mode == "site":
            model = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
            model.enabled = False
        else:
            model = session.get(AccountModel, identifier)
            if mode == "hold":
                model.manual_hold = True
            else:
                model.enabled = False
        session.add(model)
        session.commit()
    accepted = post(web, f"/accounts/{identifier}/trigger")
    assert accepted.status_code == 202
    receipt = wait_for(web, accepted)
    assert receipt["completed"] == 1
    assert feedback in web.client.get(accepted.headers["location"]).text
    web.provider.assert_not_awaited()


def test_history_filter_and_pagination_are_bounded_and_readonly(web):
    identifier = add(web)["id"]
    timestamp = datetime(2026, 11, 30, 10, tzinfo=UTC)
    with web.factory() as session:
        for number in range(12):
            session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="failed" if number % 2 else "already",
                                    started_at=timestamp + timedelta(seconds=number), message=f"history-case-{number}",
                                    evidence={"reward_confirmed": 0} if not number % 2 else {}, traces=[]))
        session.commit()
    path = f"/accounts/{identifier}/history"
    page = web.client.get(path, params={"status": "failed", "limit": 3, "offset": 3}, headers={"HX-Request": "true"})
    assert page.status_code == 200 and "<html" not in page.text
    assert page.text.count('<article class="run">') == 3
    for number in (1, 3, 5):
        assert f"history-case-{number}" in page.text
    for number in (0, 7, 9, 11):
        assert f"history-case-{number}" not in page.text
    assert "上一页" in page.text and "下一页" not in page.text
    assert 'status=failed&amp;limit=3&amp;offset=0' in page.text
    full = web.client.get(path, params={"limit": 4})
    assert full.status_code == 200 and "<html" in full.text
    assert full.text.count('<article class="run">') == 4 and "下一页" in full.text
    web.checkin_spy.get_run_history_page.assert_any_call(identifier, limit=3, offset=3, status="failed")
    web.provider.assert_not_awaited()
    web.checkin_spy.submit_batch.assert_not_called()


@pytest.mark.parametrize("params", [{"status": PRIVATE}, {"offset": -1}, {"offset": 1_000_001}, {"limit": 0}, {"limit": 101}])
def test_history_invalid_parameters_are_safe_and_do_not_execute(web, params):
    identifier = add(web)["id"]
    response = web.client.get(f"/accounts/{identifier}/history", params=params, headers={"HX-Request": "true"})
    assert response.status_code == 422 and PRIVATE not in response.text
    assert response.headers["hx-retarget"] == "#flash"
    web.provider.assert_not_awaited()


class SiteForms(Forms):
    """Read textarea values in addition to existing input/select form parsing."""
    def __init__(self, html):
        self.textarea = None
        super().__init__(html)

    def handle_starttag(self, tag, attributes):
        super().handle_starttag(tag, attributes)
        if tag == "textarea" and self.current is not None:
            self.textarea = {"name": dict(attributes).get("name"), "chunks": []}

    def handle_data(self, data):
        if self.textarea is not None:
            self.textarea["chunks"].append(data)

    def handle_endtag(self, tag):
        if tag == "textarea" and self.textarea is not None:
            self.current["fields"].append((self.textarea["name"], "".join(self.textarea["chunks"])))
            self.textarea = None
        super().handle_endtag(tag)


def test_custom_site_editor_roundtrip_preserves_unshown_protocol_and_proxy(web):
    proxy_credential = "site-editor-private"
    proxy = f"socks5h://site-editor-user:{proxy_credential}@proxy.example:1080"
    web.sites.upsert_custom_site(key="editable", name='<script>site</script>', kind="newapi", base_url="https://edit.example",
                                 backup_urls=("https://backup.example", "https://second.example"), timezone="UTC",
                                 logout_method="POST", quota_per_unit=1_000_000, login_api_path="/custom/login",
                                 sign_in_path=None, checkin_log_path="/custom/ledger", api_user_header="x-custom-user",
                                 waf_cookie_names=("safe-waf",), proxy_url=proxy, enabled=False)
    web.sites.reset_mock()
    edit = web.client.get("/sites/editable/edit", headers={"HX-Request": "true"})
    assert edit.status_code == 200 and "<html" not in edit.text
    assert "&lt;script&gt;site&lt;/script&gt;" in edit.text and proxy_credential not in edit.text
    form = next(form for form in SiteForms(edit.text).forms if form["attributes"]["action"] == "/sites/editable")
    fields = dict(form["fields"])
    assert fields["key"] == "editable" and fields["timezone"] == "UTC" and fields["logout_method"] == "POST"
    assert fields["backup_urls_text"].splitlines() == ["https://backup.example", "https://second.example"]
    assert fields["proxy_url"] == ""
    assert any(field.get("name") == "key" and "readonly" in field for field in form["inputs"])
    web.sites.upsert_custom_site.assert_not_called()
    fields["name"] = "Edited"
    saved = web.client.post("/sites/editable", content=urlencode(fields), headers={"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded"})
    assert saved.status_code == 200 and "未展示的协议字段" in saved.text
    with web.factory() as session:
        model = session.exec(select(SiteModel).where(SiteModel.key == "editable")).one()
        spec = model.to_spec(web.box)
        assert spec.backup_urls == ("https://backup.example", "https://second.example")
        assert spec.quota_per_unit == 1_000_000 and spec.login_api_path == "/custom/login"
        assert spec.sign_in_path is None and spec.checkin_log_path == "/custom/ledger"
        assert spec.api_user_header == "x-custom-user" and spec.waf_cookie_names == ("safe-waf",)
        assert spec.proxy_url == proxy and spec.logout_method == "POST" and not model.enabled
    assert proxy_credential not in saved.text
    assert web.client.get("/sites/editable/edit").status_code == 200
    web.provider.assert_not_awaited()


def test_site_deletion_preserves_builtin_accounts_and_historical_attribution(web):
    assert post(web, "/sites/agentrouter/delete").status_code == 422
    assert web.client.get("/sites/agentrouter/edit").status_code == 422
    web.sites.upsert_custom_site(key="empty", name="Empty", kind="newapi", base_url="https://empty.example")
    assert post(web, "/sites/empty/delete").status_code == 200
    assert web.client.get("/sites/empty/edit").status_code == 404
    web.sites.upsert_custom_site(key="occupied", name="Occupied", kind="newapi", base_url="https://occupied.example")
    web.accounts.create_account(name="attached", site_key="occupied", credentials={"auth_type": "session"})
    refused = post(web, "/sites/occupied/delete")
    assert refused.status_code == 422 and "关联账号" in refused.text
    web.sites.upsert_custom_site(key="historical", name="Historical", kind="newapi", base_url="https://history.example")
    identifier = add(web)["id"]
    with web.factory() as session:
        session.add(RunLogModel(account_id=identifier, site_key="historical", status="success", reward=1))
        session.commit()
    refused = post(web, "/sites/historical/delete")
    assert refused.status_code == 422 and "历史运行证据" in refused.text
    assert web.sites.get_site("historical")["key"] == "historical"
    web.provider.assert_not_awaited()


@pytest.mark.parametrize("path", ["/sites/anyrouter/delete", "/sites/anyrouter", "/accounts/1/trigger"])
def test_operational_posts_still_require_auth_and_csrf_before_service_calls(web, path):
    assert web.client.post(path, headers={"X-Admin-Token": "wrong"}).status_code == 401
    # Some form routes validate mandatory fields before CSRF; both must reject without service calls.
    assert web.client.post(path).status_code in {403, 422}
    assert not web.sites.mock_calls and not web.checkin_spy.mock_calls


@pytest.mark.parametrize("code,visible", [("account_busy", "账号正在运行"), ("invalid_cron", "定时计划无效"),
    ("invalid_cookie_scope", "Cookie 作用域"), ("revision_conflict", "配置已被其他操作更新"),
    (PRIVATE, "配置无效")])
def test_typed_business_errors_are_whitelisted_not_exception_text(web, caplog, code, visible):
    identifier = add(web)["id"]
    web.account_spy.pause.side_effect = SafeUserError(code, PRIVATE)
    response = post(web, f"/accounts/{identifier}/pause")
    assert response.status_code == 422 and visible in response.text
    assert PRIVATE not in response.text and PRIVATE not in caplog.text
    assert response.headers["hx-retarget"] == "#flash"


def test_dashboard_and_notification_gets_show_health_without_outbox_payload_or_dispatch(web):
    identifier = add(web)["id"]
    service = NotificationService(web.factory, web.box)
    web.services.notification_service = service
    channel = service.create_channel(kind="telegram", chat_id="-100123", token="123456:private-notification-token")
    now = datetime.now(UTC)
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        account.manual_hold = True
        session.add(account)
        run = RunLogModel(account_id=identifier, site_key="agentrouter", status="unverified", started_at=now)
        session.add(run)
        session.flush()
        for status, cid, error in [("sent", channel["id"], None), ("sent", channel["id"], "policy_suppressed"),
                                   ("pending", channel["id"], "delivery_failed"), ("failed", None, "no_enabled_channel")]:
            session.add(NotificationOutboxModel(run_id=run.id, channel_id=cid, status=status, last_error=error,
                                                last_attempt_at=now, created_at=now, payload={"private": PRIVATE}))
        session.commit()
    page = web.client.get("/")
    assert page.status_code == 200
    assert "通知健康 · 近 24 小时" in page.text
    # Each delivery count is its own metric card; assert the numbers, not the prose.
    for label, value in (("成功", "1"), ("策略跳过", "1"), ("待发送 / 重试", "1"), ("失败", "1")):
        assert f'<span class="health-label">{label}</span>' in page.text
        assert f'<span class="health-value num">{value}</span>' in page.text
    assert "需要关注的账号" in page.text and f'/accounts/{identifier}/history' in page.text
    assert "不会重放签到" in page.text and PRIVATE not in page.text
    notifications = web.client.get("/notifications")
    assert notifications.status_code == 200 and "无可用或已删除渠道" in notifications.text
    assert PRIVATE not in notifications.text and "private-notification-token" not in notifications.text
    web.checkin_spy.submit_batch.assert_not_called()
    web.provider.assert_not_awaited()


def test_dashboard_drilldown_matches_last_result_not_operational_flags(web):
    now = datetime(2026, 12, 12, 4, tzinfo=UTC)
    web.accounts.clock = web.checkins.clock = lambda: now
    statuses = ("success", "failed", "manual_required", "unverified", "not_run")
    ids = {s: web.accounts.create_account(name=s, site_key="agentrouter", credentials={"auth_type": "session"})["id"]
           for s in statuses}
    web.accounts.pause(ids["success"])
    with web.factory() as session:
        # Same finish timestamp: larger id wins. Last account has a failure
        # yesterday and a hold, neither of which makes it a failure today.
        for group, result, day in (("success", "failed", None), ("success", "already", ""),
                                   ("failed", "failed", None), ("manual_required", "manual_required", None),
                                   ("unverified", "unverified", None), ("not_run", "failed", "2026-12-11")):
            session.add(RunLogModel(account_id=ids[group], site_key="agentrouter", status=result,
                                    business_date=day, started_at=now, finished_at=now))
        session.get(AccountModel, ids["not_run"]).manual_hold = True
        session.commit()
    dashboard = web.client.get("/").text
    assert 'aria-label="今日执行进度" value="4" max="5"' in dashboard and '>80%</strong>' in dashboard
    assert 'aria-label="今日成功率" value="1" max="4"' in dashboard and '>25%</strong>' in dashboard
    assert "今日已结算" not in dashboard
    for key in statuses:
        assert f'href="/accounts?today={key}"' in dashboard
        page = web.client.get("/accounts", params={"today": key})
        assert page.status_code == 200 and f'value="{key}" selected' in page.text
        assert page.text.count("data-account-row") == 1 and f'id="account-row-{ids[key]}"' in page.text
        fragment = web.client.get("/accounts", params={"today": key, "site_key": "agentrouter"}, headers={"HX-Request": "true"})
        assert fragment.text.count("data-account-row") == 1 and f'id="account-row-{ids[key]}"' in fragment.text
        assert "<html" not in fragment.text
    assert 'href="/accounts?today=failed&amp;site_key=agentrouter"' in dashboard
    empty = web.client.get("/accounts?today=failed&site_key=anyrouter", headers={"HX-Request": "true"})
    assert "没有匹配当前筛选条件" in empty.text and "data-account-row" not in empty.text
    assert web.client.get("/accounts?today=other").status_code == 422
    web.provider.assert_not_awaited()


def test_no_results_have_no_success_rate_and_create_preserves_view_scope(web):
    empty = web.client.get("/").text
    assert '<progress' not in empty and '近 7 天暂无签到记录' in empty
    created = post(web, "/accounts?today=failed&site_key=anyrouter", {
        "name": "fresh-account", "site_key": "agentrouter", "auth_type": "password",
        "username": "demo@example.test", "password": PRIVATE})
    assert created.status_code == 200 and "账号已创建" in created.text
    assert "没有匹配当前筛选条件" in created.text and "fresh-account" not in created.text
    assert web.accounts.list_accounts()[0]["site_key"] == "agentrouter"
    dashboard = web.client.get("/", headers={"HX-Request": "true"}).text
    assert 'aria-label="今日执行进度" value="0" max="1"' in dashboard
    assert 'aria-label="今日成功率"' not in dashboard and '>—</strong>' in dashboard
    web.provider.assert_not_awaited()


def test_accounts_site_query_filter_and_enhanced_controls_keep_csp_clean(web):
    add(web)
    web.accounts.create_account(name="any-one", site_key="anyrouter", credentials={"auth_type": "session"})

    filtered = web.client.get("/accounts", params={"site_key": "anyrouter"}, headers={"HX-Request": "true"})
    assert filtered.status_code == 200 and "<html" not in filtered.text
    assert "any-one" in filtered.text and "demo" not in filtered.text

    page = web.client.get("/accounts")
    assert page.status_code == 200
    assert 'data-auth-tab="session"' in page.text and 'data-toggle-visibility' in page.text
    assert 'data-cookie-parse-hint' in page.text and 'data-filter-state="attention"' in page.text
    assert 'data-filter-search' in page.text

    templates_dir = Path(web_package.__file__).resolve().parent / "templates"
    templates = sorted(templates_dir.glob("*.html"))
    assert templates, f"No packaged templates found in {templates_dir}"
    for tpl in templates:
        body = tpl.read_text(encoding="utf-8")
        assert "style=" not in body, f"inline style breaks strict CSP in {tpl.name}"
        if tpl.name != "base.html":
            assert "<script" not in body, f"inline script breaks strict CSP in {tpl.name}"
