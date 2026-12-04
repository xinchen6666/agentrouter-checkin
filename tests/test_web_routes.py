"""Web permissions, HTMX service feedback and encrypted credential workflows."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from checkin_app.bot.commands import BotAdminGate
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, BotBindingModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, VerificationEvidence
from checkin_app.web import WebSettings, create_app
from checkin_app.web.runtime import WebServices

TOKEN = "private-web-admin-test-token"
PRIVATE = "private-credential-never-returned"


@pytest.fixture
def web(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "web.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "web.key")
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "confirmed " + PRIVATE,
                                                   verification=VerificationEvidence(reward_confirmed=25)))
    accounts = AccountService(factory, box)
    runner = CheckinRunner(factory, box, run_checkin_fn=provider, site_interval=(0, 0))
    checkins = CheckinService(factory, runner)
    account_spy, checkin_spy = Mock(wraps=accounts), Mock(wraps=checkins)
    checkin_spy.trigger_checkin = AsyncMock(wraps=checkins.trigger_checkin)
    sites = Mock(wraps=SiteService(factory, box))
    gate = Mock(wraps=BotAdminGate(factory))
    settings = WebSettings(_env_file=None, admin_token=TOKEN, db_url=f"sqlite:///{tmp_path}/web.db",
                           secret_key_path=tmp_path / "web.key", instance_lock_path=tmp_path / ".web.lock")
    services = WebServices(account_spy, checkin_spy, sites, gate)
    with TestClient(create_app(settings, services=services)) as client:
        client.headers["X-Admin-Token"] = TOKEN
        assert client.get("/").status_code == 200
        account_spy.reset_mock()
        checkin_spy.reset_mock()
        sites.reset_mock()
        yield SimpleNamespace(client=client, accounts=accounts, account_spy=account_spy, checkins=checkins,
                              checkin_spy=checkin_spy, sites=sites, gate=gate, box=box,
                              factory=factory, provider=provider, settings=settings, services=services)
    engine.dispose()


def add(web, **fields):
    return web.accounts.create_account(name="demo", site_key="agentrouter", jitter_seconds=0,
                                       credentials={"auth_type": "password", "username": "mail@example.test", "password": PRIVATE}, **fields)


def post(web, url, data=None, **headers):
    if url == "/accounts/trigger-all" or re.fullmatch(r"/accounts/\d+/trigger", url):
        data = {"request_id": uuid.uuid4().hex, **(data or {})}
    return web.client.post(url, data=data, headers={"HX-Request": "true", "X-CSRF-Token": web.client.cookies["checkin_csrf"], **headers})


@pytest.mark.parametrize("path", ["/", "/accounts", "/accounts/1/edit", "/accounts/1/history", "/binding", "/sites", "/static/htmx.min.js", "/docs", "/openapi.json"])
def test_every_management_get_requires_proxy_token(web, path):
    response = web.client.get(path, headers={"X-Admin-Token": "wrong"})
    assert response.status_code == 401
    assert TOKEN not in response.text and PRIVATE not in response.text
    web.account_spy.list_accounts.assert_not_called()
    web.checkin_spy.get_stats.assert_not_called()
    web.gate.generate_binding_code.assert_not_called()


@pytest.mark.parametrize("path", ["/accounts", "/accounts/1", "/accounts/1/trigger", "/accounts/1/pause", "/accounts/1/resume", "/accounts/1/credentials", "/accounts/1/delete", "/accounts/1/clear-hold", "/binding/generate", "/binding/consume", "/sites"])
def test_mutations_require_auth_before_parsing_or_service_calls(web, path):
    response = web.client.post(path, headers={"X-Admin-Token": "wrong"}, data={"password": PRIVATE})
    assert response.status_code == 401
    assert PRIVATE not in response.text
    assert not web.account_spy.mock_calls and not web.checkin_spy.mock_calls


@pytest.mark.parametrize("token", [None, "", "   "])
def test_missing_configured_token_fails_closed(tmp_path, token):
    settings = WebSettings(_env_file=None, admin_token=token, instance_lock_path=tmp_path / "lock")
    with TestClient(create_app(settings)) as client:
        assert client.get("/").status_code == 503
        assert client.get("/healthz").status_code == 503
        assert client.get("/static/app.js").status_code == 503
    assert not (tmp_path / "lock").exists()


def test_only_exact_single_header_is_accepted_and_health_is_minimal(web):
    with TestClient(create_app(web.settings, services=web.services)) as client:
        assert client.get("/", params={"admin_token": TOKEN}).status_code == 401
        assert client.get("/", auth=("admin", TOKEN)).status_code == 401
        assert client.get("/", headers=[("X-Admin-Token", TOKEN), ("X-Admin-Token", "wrong")]).status_code == 401
        response = client.get("/healthz")
        assert response.status_code == 200 and response.json() == {"status": "ok"}
        assert client.get("/docs", headers={"X-Admin-Token": TOKEN}).status_code == 404


def test_security_headers_and_local_htmx_no_admin_token_in_html(web):
    response = web.client.get("/accounts")
    assert response.status_code == 200
    assert "/static/htmx.min.js" in response.text and "hx-post=" in response.text
    assert TOKEN not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert "httponly" in response.headers.get("set-cookie", "").lower() or web.client.cookies.get("checkin_csrf")
    asset = web.client.get("/static/htmx.min.js")
    assert asset.status_code == 200 and len(asset.content) > 40000
    assert 'version:"2.0.11"' in asset.text


def test_csrf_missing_forged_and_cross_origin_are_rejected(web):
    account = add(web)
    path = f"/accounts/{account['id']}/pause"
    assert web.client.post(path).status_code == 403
    assert web.client.post(path, headers={"X-CSRF-Token": "forged"}).status_code == 403
    assert post(web, path, Origin="https://evil.example").status_code == 403
    assert post(web, path, **{"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not web.account_spy.pause.called
    assert web.accounts.get_account(account["id"])["enabled"]
    assert post(web, path, Origin="http://testserver:80").status_code == 200
    web.account_spy.pause.assert_called_once_with(account["id"])


def test_form_csrf_supported_and_forged_double_submit_cookie_rejected(web):
    account = add(web)
    path = f"/accounts/{account['id']}/pause"
    response = web.client.post(path, data={"csrf_token": web.client.cookies["checkin_csrf"]})
    assert response.status_code == 200
    web.client.cookies.clear()
    web.client.cookies.set("checkin_csrf", "attacker-controlled")
    assert web.client.post(path, data={"csrf_token": "attacker-controlled"}).status_code == 403


def test_dashboard_and_account_fragments_use_services_and_escape_text(web):
    add(web, note="<script>alert(1)</script>")
    dashboard = web.client.get("/")
    assert "累计确认奖励" in dashboard.text
    web.checkin_spy.get_stats.assert_called_once_with()
    fragment = web.client.get("/", headers={"HX-Request": "true"})
    assert 'id="dashboard-stats"' in fragment.text and "<html" not in fragment.text
    accounts = web.client.get("/accounts", headers={"HX-Request": "true"})
    assert 'id="account-row-1"' in accounts.text and "<html" not in accounts.text
    web.account_spy.list_accounts.assert_called_once_with()
    editor = web.client.get("/accounts/1/edit", headers={"HX-Request": "true"})
    assert "&lt;script&gt;" in editor.text and "<script>alert(1)</script>" not in editor.text
    assert PRIVATE not in editor.text and "secret_cipher" not in editor.text


def test_account_create_update_pause_resume_and_delete_feedback(web):
    created = post(web, "/accounts", {"name": "new", "site_key": "agentrouter", "auth_type": "password",
                                      "username": "mail@example.test", "password": PRIVATE})
    assert created.status_code == 200 and "账号已创建" in created.text
    web.account_spy.create_account.assert_called_once()
    account = web.accounts.list_accounts()[0]
    identifier = account["id"]
    updated = post(web, f"/accounts/{identifier}", {"name": "renamed", "cron_expr": "15 2 * * *", "jitter_seconds": "30", "note": "memo"})
    assert updated.status_code == 200 and "renamed" in updated.text
    web.account_spy.update_account.assert_called_once_with(identifier, {"name": "renamed", "cron_expr": "15 2 * * *", "jitter_seconds": 30, "note": "memo"})
    assert "已暂停" in post(web, f"/accounts/{identifier}/pause").text
    assert not web.accounts.get_account(identifier)["enabled"]
    assert "已启用" in post(web, f"/accounts/{identifier}/resume").text
    assert web.accounts.get_account(identifier)["enabled"]
    deleted = post(web, f"/accounts/{identifier}/delete")
    assert deleted.status_code == 200 and deleted.text == ""
    assert "flash" in deleted.headers["hx-trigger"]
    web.account_spy.delete_account.assert_called_once_with(identifier)
    assert web.accounts.list_accounts() == []


@pytest.mark.parametrize("raw,expected_api_user", [("Cookie: session=private-session; api_user=42", "42"),
    ("curl 'https://ps.air-outer.com/api/user/self' -H 'Cookie: session=private-session; Path=/; Secure' -H 'new-api-user: 99'", "99")])
def test_cookie_import_calls_set_credentials_keeps_scope_and_never_echoes(web, raw, expected_api_user):
    identifier = add(web)["id"]
    result = post(web, f"/accounts/{identifier}/credentials", {"auth_type": "session", "cookie_input": raw})
    assert result.status_code == 200 and "加密更新" in result.text
    payload = web.account_spy.set_credentials.call_args.args[1]
    assert payload["cookies"] == {"session": "private-session", **({"api_user": "42"} if expected_api_user == "42" else {})}
    assert payload["api_user"] == expected_api_user
    if expected_api_user == "99":
        assert payload["cookie_attributes"]["session"] == {"path": "/", "secure": True}
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        assert b"private-session" not in account.secret_cipher
        saved = web.box.decrypt(account.secret_cipher)
        assert saved["cookies"]["session"] == "private-session" and "session" not in saved
    for path in ["/accounts", f"/accounts/{identifier}/edit", f"/accounts/{identifier}/history"]:
        text = web.client.get(path).text
        assert "private-session" not in text and PRIVATE not in text and raw not in text


def test_password_update_encrypted_and_manual_hold_is_explicit(web):
    identifier = add(web)["id"]
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        account.manual_hold = True
        account.consecutive_failures = 3
        session.add(account)
        session.commit()
    response = post(web, f"/accounts/{identifier}/credentials", {"auth_type": "password", "username": "replacement", "password": "replacement-private"})
    assert response.status_code == 200 and "replacement-private" not in response.text
    web.account_spy.set_credentials.assert_called_once_with(identifier, {"auth_type": "password", "username": "replacement", "password": "replacement-private"})
    assert web.accounts.get_account(identifier)["manual_hold"]
    with web.factory() as session:
        encrypted = session.get(AccountModel, identifier).secret_cipher
        assert b"replacement-private" not in encrypted
        assert web.box.decrypt(encrypted)["password"] == "replacement-private"
    assert "人工暂停已解除" in post(web, f"/accounts/{identifier}/clear-hold").text
    assert not web.accounts.get_account(identifier)["manual_hold"]
    web.account_spy.clear_manual_hold.assert_called_once_with(identifier)


def test_trigger_and_history_feedback_use_checkin_service_without_secret_leaks(web):
    identifier = add(web)["id"]
    response = post(web, f"/accounts/{identifier}/trigger")
    assert response.status_code == 202 and "单账号签到已受理" in response.text
    assert PRIVATE not in response.text and TOKEN not in response.text
    assert web.checkin_spy.submit_batch.call_args.kwargs["account_id"] == identifier
    web.checkin_spy.trigger_checkin.assert_not_awaited()
    web.client.portal.call(web.checkins.wait_batch, response.headers["location"].split("/")[-1])
    web.provider.assert_awaited_once()
    history = web.client.get(f"/accounts/{identifier}/history", headers={"HX-Request": "true"})
    assert history.status_code == 200 and "25.00" in history.text and "<html" not in history.text
    assert PRIVATE not in history.text
    web.checkin_spy.get_run_history_page.assert_called_once_with(identifier, limit=50, offset=0, status="")
    assert web.checkins.get_stats()["total_reward"] == 25


def test_history_and_account_row_show_available_balance(web):
    """余额必须可见：上游已返回 quota 时不能只显示奖励和变动。"""
    from checkin_app.providers.types import BalanceSnapshot

    identifier = add(web)["id"]
    web.provider.return_value = CheckinOutcome(
        CheckinStatus.SUCCESS, "confirmed", verification=VerificationEvidence(reward_confirmed=25),
        balance_before=BalanceSnapshot(quota=1000.5, used=20.0), balance_after=BalanceSnapshot(quota=1025.5, used=20.0),
        balance_delta=25.0,
    )
    accepted = post(web, f"/accounts/{identifier}/trigger")
    web.client.portal.call(web.checkins.wait_batch, accepted.headers["location"].split("/")[-1])

    history = web.client.get(f"/accounts/{identifier}/history", headers={"HX-Request": "true"})
    assert history.status_code == 200
    assert "可用余额：$1025.50" in history.text
    assert "已用 $20.00" in history.text
    assert "本次变动：+25.00" in history.text
    assert "已确认奖励：$25.00" in history.text

    rows = web.client.get("/accounts", headers={"HX-Request": "true"})
    assert rows.status_code == 200
    assert "可用余额：$1025.50" in rows.text and "变动 +25.00" in rows.text


def test_history_shows_unconfirmed_balance_without_snapshot(web):
    """上游未返回余额时必须明确标注未确认，不能伪装成 $0.00。"""
    identifier = add(web)["id"]
    accepted = post(web, f"/accounts/{identifier}/trigger")
    web.client.portal.call(web.checkins.wait_batch, accepted.headers["location"].split("/")[-1])
    history = web.client.get(f"/accounts/{identifier}/history", headers={"HX-Request": "true"})
    assert history.status_code == 200
    assert "可用余额：<span class=\"muted\">未确认</span>" in history.text
    assert "可用余额：$0.00" not in history.text
    assert "本次变动" not in history.text


def test_site_local_run_and_next_schedule_times_are_explicit_in_page(web):
    from checkin_app.infra.models import RunLogModel
    identifier = add(web)["id"]
    timestamp = datetime(2026, 12, 1, 17, 0, tzinfo=UTC)
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        account.next_run_at = timestamp
        session.add(account)
        session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="already", message="verified",
                                started_at=timestamp, finished_at=timestamp, evidence={"reward_confirmed":None}))
        session.commit()
    rows = web.client.get("/accounts", headers={"HX-Request":"true"})
    assert rows.text.count("2026-12-02 01:00:00 (Asia/Shanghai, UTC+08:00)") == 2
    history = web.client.get(f"/accounts/{identifier}/history", headers={"HX-Request":"true"})
    assert "2026-12-02 01:00:00 (Asia/Shanghai, UTC+08:00)" in history.text
    assert "金额未确认" in history.text and "已确认奖励：$0.00" not in history.text


def test_batch_http_acceptance_is_fast_progress_readonly_and_reposts_are_observers(web):
    import asyncio
    import time
    async def gates():
        return asyncio.Event(), asyncio.Event()
    started, release = web.client.portal.call(gates)
    async def provider(*args,**kwargs):
        started.set()
        await release.wait()
        return CheckinOutcome(CheckinStatus.SUCCESS,"confirmed " + PRIVATE,verification=VerificationEvidence(reward_confirmed=25))
    web.provider.side_effect = provider
    add(web)
    operation = "web-batch-once-operation-123"
    before = time.monotonic()
    response = post(web,"/accounts/trigger-all",{"request_id":operation})
    assert response.status_code == 202 and time.monotonic()-before < 2
    assert "批量签到已受理" in response.text and "every 2s" in response.text
    assert "确认奖励：金额未确认" in response.text and "已知余额合计：未知" in response.text
    web.client.portal.call(started.wait)
    job_id = response.headers["location"].split("/")[-1]
    page = web.client.get("/accounts")
    assert page.text.count('id="batch-progress"') == 1
    repeated = post(web,"/accounts/trigger-all",{"request_id":operation})
    assert repeated.headers["location"] == response.headers["location"]
    snapshot = web.client.get(f"/api/batches/{job_id}")
    assert snapshot.json()["status"] == "running" and PRIVATE not in snapshot.text
    assert web.client.get(f"/api/batches/{job_id}",headers={"X-Admin-Token":"wrong"}).status_code == 401
    assert web.client.get(f"/batches/{job_id}",headers={"X-Admin-Token":"wrong"}).status_code == 401
    async def finish():
        release.set()
        return await web.checkins.wait_batch(job_id)
    final = web.client.portal.call(finish)
    assert final["status"] == "completed" and final["completed"] == 1
    assert "every 2s" not in web.client.get(response.headers["location"]).text
    post(web,"/accounts/trigger-all",{"request_id":operation})
    web.provider.assert_awaited_once()
    missing_id = web.client.post("/accounts/trigger-all",headers={"HX-Request":"true","X-CSRF-Token":web.client.cookies["checkin_csrf"]})
    assert missing_id.status_code == 422 and "不要盲目" in missing_id.text


@pytest.mark.parametrize("case", ["empty", "unknown", "zero", "interrupted"])
def test_batch_progress_distinguishes_unknown_or_empty_amount_from_confirmed_zero(web, case):
    import asyncio
    if case != "empty":
        add(web)
    if case == "interrupted":
        async def make_event():
            return asyncio.Event()
        entered = web.client.portal.call(make_event)
        async def blocked(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        web.provider.side_effect = blocked
    else:
        amount = 0 if case == "zero" else None
        web.provider.return_value = CheckinOutcome(CheckinStatus.SUCCESS, "ledger evidence",
            verification=VerificationEvidence(log_confirmed_today=True, reward_confirmed=amount))
    response = post(web, "/accounts/trigger-all")
    assert response.status_code == (200 if case == "empty" else 202)
    job_id = response.headers["location"].split("/")[-1]
    if case == "interrupted":
        web.client.portal.call(entered.wait)
        web.client.portal.call(web.checkins.stop)
    else:
        web.client.portal.call(web.checkins.wait_batch, job_id)
    status = web.client.get(response.headers["location"])
    snapshot = web.client.get(f"/api/batches/{job_id}").json()
    assert snapshot["balance_known"] == 0 and "已知余额合计：未知" in status.text
    if case == "zero":
        assert "确认奖励：$0.00" in status.text and snapshot["reward_known"] == 1
        assert snapshot["reward_unknown"] == 0
    else:
        assert "确认奖励：金额未确认" in status.text and "确认奖励：$0.00" not in status.text
        assert snapshot["reward_known"] == 0 and snapshot["reward_unknown"] == (0 if case == "empty" else 1)
    assert PRIVATE not in status.text


def test_browser_cookie_json_form_and_recommended_auth_selection(web):
    import json
    page = web.client.get("/accounts")
    assert 'data-auth-default="password"' in page.text
    assert 'value="password" selected' in page.text
    assert "Cookie / Token 模式仅能只读核验" in page.text
    response = post(web,"/accounts",{"name":"email-default", "site_key":"agentrouter", "username":"owner@example.test", "password":PRIVATE})
    assert response.status_code == 200
    assert web.accounts.list_accounts()[0]["auth_type"] == "password"
    cookie = [{"name":"session", "value":PRIVATE,"domain":"anyrouter.top","path":"/api","secure":True,"hostOnly":True}]
    response = post(web,"/accounts",{"name":"json-cookie", "site_key":"anyrouter", "auth_type":"session", "cookie_input":json.dumps(cookie)})
    assert response.status_code == 200 and PRIVATE not in response.text
    accounts = web.accounts.list_accounts()
    imported = next(account for account in accounts if account["name"] == "json-cookie")
    with web.factory() as session:
        payload = web.box.decrypt(session.get(AccountModel,imported["id"]).secret_cipher)
        assert payload["cookie_attributes"]["session"]["host_only"] is True
        assert payload["cookie_attributes"]["session"]["path"] == "/api"
    bad = [{**cookie[0],"domain":"linux.do"}]
    assert post(web,"/accounts",{"name":"foreign-cookie", "site_key":"anyrouter","auth_type":"session","cookie_input":json.dumps(bad)}).status_code == 422


def test_binding_invitation_discovers_identity_silently_until_web_approval(web):
    from checkin_app.bot.commands import CommandRouter
    from checkin_app.bot.models import BotBindingRequestModel
    assert web.client.post("/binding/invite",data={"platform":"telegram"}).status_code == 403
    response = post(web,"/binding/invite",{"platform":"telegram"})
    assert response.status_code == 200 and "保持静默" in response.text and "确认平台用户与会话" in response.text
    code = re.search(r"data-binding-code>([^<]+)</code>",response.text).group(1)
    router = CommandRouter(web.accounts,web.checkins,web.sites,web.gate)
    assert web.client.portal.call(router.handle,"telegram","123","-100","绑定 " + code,"bind-message") is None
    assert web.gate.get_binding("telegram","123","-100") is None
    pending = web.client.get("/binding/requests")
    assert "123" in pending.text and "-100" in pending.text and code not in pending.text
    with web.factory() as session:
        candidate = session.exec(select(BotBindingRequestModel).where(BotBindingRequestModel.status == "pending")).one()
        assert candidate.code_hash is None
        identifier = candidate.id
    approved = post(web,f"/binding/requests/{identifier}/approve")
    assert approved.status_code == 200 and "确认绑定" in approved.text
    binding = web.gate.get_binding("telegram","123","-100")
    assert binding is not None and binding.is_admin is False
    assert web.gate.get_binding("telegram","123","other-chat") is None
    assert post(web,f"/binding/requests/{identifier}/approve",{"is_admin":"true"}).status_code in {404,422}
    assert web.gate.get_binding("telegram","123","-100").is_admin is False
    web.client.portal.call(router.stop)


@pytest.mark.parametrize("state,feedback", [("already_running", "正在执行中"), ("manual_hold", "需人工处理"), ("paused", "已暂停"), ("disabled", "已暂停"), ("site_disabled", "已停用")])
def test_trigger_special_results_are_visible(web, state, feedback):
    identifier = add(web)["id"]
    web.checkins.runner.execute = AsyncMock(return_value=state)
    response = post(web, f"/accounts/{identifier}/trigger")
    assert response.status_code == 202
    web.client.portal.call(web.checkins.wait_batch, response.headers["location"].split("/")[-1])
    progress = web.client.get(response.headers["location"])
    assert progress.status_code == 200 and feedback in progress.text
    web.checkin_spy.trigger_checkin.assert_not_awaited()


def test_service_errors_have_safe_htmx_feedback_and_no_exception_text(web, caplog):
    add(web)
    for failure, status in [(LookupError(PRIVATE), 404), (ValueError(PRIVATE), 422), (RuntimeError(PRIVATE), 503)]:
        web.account_spy.pause.side_effect = failure
        response = post(web, "/accounts/1/pause")
        assert response.status_code == status
        assert response.headers["hx-retarget"] == "#flash" and "<html" not in response.text
        assert PRIVATE not in response.text and PRIVATE not in caplog.text


def test_validation_and_size_errors_never_echo_submitted_credentials(web):
    identifier = add(web)["id"]
    response = post(web, f"/accounts/{identifier}/credentials", {"auth_type": PRIVATE, "password": PRIVATE})
    assert response.status_code == 422 and PRIVATE not in response.text
    assert post(web, f"/accounts/{identifier}/credentials", {"auth_type": "session", "cookie_input": "invalid"}).status_code == 422
    large = post(web, f"/accounts/{identifier}/credentials", {"password": PRIVATE * 3000})
    assert large.status_code == 413 and PRIVATE not in large.text
    web.account_spy.set_credentials.assert_not_called()
    assert web.client.get(f"/accounts/{identifier}/trigger").status_code == 405


def test_binding_generate_consume_one_time_and_mismatched_identity(web):
    assert web.client.get("/binding").status_code == 200
    web.gate.generate_binding_code.assert_not_called()
    generated = post(web, "/binding/generate", {"platform": "telegram", "user_id": "123"})
    assert generated.status_code == 200
    web.gate.generate_binding_code.assert_called_once_with("telegram", "123", ttl_seconds=600)
    code = re.search(r"data-binding-code>([^<]+)</code>", generated.text).group(1)
    wrong = post(web, "/binding/consume", {"platform": "telegram", "user_id": "other", "chat_id": "456", "code": code})
    assert wrong.status_code == 422 and code not in wrong.text
    data = {"platform": "telegram", "user_id": "123", "chat_id": "456", "code": code}
    response = post(web, "/binding/consume", data)
    assert response.status_code == 200 and "已绑定" in response.text and code not in response.text
    binding = web.gate.get_binding("telegram", "123", "456")
    assert binding.enabled and not binding.is_admin and binding.binding_code is None
    web.gate.consume_binding_code.assert_called_with(code, "telegram", "123", "456")
    assert post(web, "/binding/consume", data).status_code == 422


def test_expired_binding_code_is_rejected(web):
    code = web.gate.generate_binding_code("feishu", "ou_demo")
    with web.factory() as session:
        placeholder = session.exec(select(BotBindingModel).where(BotBindingModel.binding_code == code)).one()
        placeholder.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.add(placeholder)
        session.commit()
    response = post(web, "/binding/consume", {"platform": "feishu", "user_id": "ou_demo", "chat_id": "oc_demo", "code": code})
    assert response.status_code == 422 and "已过期" in response.text and code not in response.text
    assert web.gate.get_binding("feishu", "ou_demo", "oc_demo") is None


def test_custom_site_configuration_calls_site_service(web):
    assert web.client.get("/sites").status_code == 200
    values = {"key": "demo", "name": "Demo", "kind": "newapi", "base_url": "https://demo.example", "timezone": "UTC"}
    response = post(web, "/sites", values)
    assert response.status_code == 200 and "demo.example" in response.text
    web.sites.upsert_custom_site.assert_called_once_with({**values, "logout_method": "GET"})
    assert post(web, "/sites", {**values, "key": "agentrouter"}).status_code == 422
    assert post(web, "/sites", {**values, "base_url": "https://127.0.0.1"}).status_code == 422


def test_binding_list_grant_revoke_disable_enable_delete_and_oob_refresh(web):
    code = web.gate.generate_binding_code("feishu", "managed")
    pending = web.client.get("/binding")
    assert "已绑定身份列表" in pending.text and code not in pending.text
    response = post(web, "/binding/consume", {"platform": "feishu", "user_id": "managed", "chat_id": "chat", "code": code, "is_admin": "true"})
    assert response.status_code == 200 and "已授予管理员" in response.text
    assert 'id="bindings-list"' in response.text and 'hx-swap-oob="outerHTML"' in response.text
    assert 'id="binding-result" hx-swap-oob="innerHTML"' in response.text
    web.gate.consume_binding_code.assert_called_once_with(code, "feishu", "managed", "chat", is_admin=True)
    identifier = web.gate.get_binding("feishu", "managed", "chat").id
    page = web.client.get("/binding")
    assert "撤销管理员" in page.text and "停用绑定" in page.text and "hx-confirm=" in page.text
    assert code not in page.text and code not in response.text
    assert "权限已撤销" in post(web, f"/binding/{identifier}/admin").text
    assert not web.gate.get_binding("feishu", "managed", "chat").is_admin
    assert "权限已授予" in post(web, f"/binding/{identifier}/admin").text
    assert web.gate.get_binding("feishu", "managed", "chat").is_admin
    assert "绑定已停用" in post(web, f"/binding/{identifier}/toggle").text
    assert web.gate.get_binding("feishu", "managed", "chat") is None
    assert "绑定已启用" in post(web, f"/binding/{identifier}/toggle").text
    deleted = post(web, f"/binding/{identifier}/delete")
    assert deleted.status_code == 200 and "绑定已删除" in deleted.text
    assert web.gate.list_bindings() == []


@pytest.mark.parametrize("action", ["admin", "toggle", "delete"])
def test_binding_unknown_id_is_safe_404(web, action):
    response = post(web, f"/binding/99999/{action}")
    assert response.status_code == 404 and response.headers["hx-retarget"] == "#flash"


@pytest.mark.parametrize("path", ["/binding/1/admin", "/binding/1/toggle", "/binding/1/delete", "/accounts/trigger-all"])
def test_new_mutations_require_auth_and_csrf(web, path):
    assert web.client.post(path, headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert web.client.post(path).status_code == 403
    assert post(web, path, Origin="https://evil.example").status_code == 403
    assert not web.gate.mock_calls
    assert not web.account_spy.mock_calls and not web.checkin_spy.mock_calls


def test_account_proxy_create_preserve_replace_and_explicit_clear(web):
    proxy = "socks5h://proxy-user:proxy-private@proxy.example:1080"
    response = post(web, "/accounts", {"name": "proxied", "site_key": "anyrouter", "auth_type": "session",
                                       "cookie_input": "session=private-session", "proxy_override": proxy})
    assert response.status_code == 200 and "proxy-private" not in response.text
    identifier = web.accounts.list_accounts()[0]["id"]
    editor = web.client.get(f"/accounts/{identifier}/edit")
    assert "socks5h://proxy.example:1080" in editor.text
    assert "proxy-private" not in editor.text and "proxy-user" not in editor.text and "private-session" not in editor.text
    fields = {"name": "proxied", "cron_expr": "0 1 * * *", "jitter_seconds": "0", "proxy_override": ""}
    assert post(web, f"/accounts/{identifier}", fields).status_code == 200
    assert "proxy_override" not in web.account_spy.update_account.call_args.args[1]
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        assert account.proxy_override == "socks5h://proxy.example:1080"
        assert web.box.decrypt(account.secret_cipher)["proxy_override"] == proxy
    replacement = "http://new-user:{{PASSWORD_l9qpsyph}}@new-proxy.example:8080"
    assert post(web, f"/accounts/{identifier}", {**fields, "proxy_override": replacement}).status_code == 200
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        assert account.proxy_override == "http://new-proxy.example:8080"
        assert web.box.decrypt(account.secret_cipher)["proxy_override"] == replacement
    assert post(web, f"/accounts/{identifier}", {**fields, "clear_proxy": "true", "proxy_override": "ignored-invalid"}).status_code == 200
    assert web.account_spy.update_account.call_args.args[1]["proxy_override"] is None
    assert web.accounts.get_account(identifier)["proxy_override"] is None


def test_proxy_validation_errors_and_model_reprs_never_echo_password(web, caplog):
    from checkin_app.web.app import AccountEditInput, AccountInput, SiteInput
    invalid = "ftp://proxy-user:proxy-private@proxy.example"
    fields = {"name": "invalid", "site_key": "anyrouter", "auth_type": "session", "cookie_input": "session=private-session", "proxy_override": invalid}
    response = post(web, "/accounts", fields)
    assert response.status_code == 422
    assert "proxy-private" not in response.text and "proxy-private" not in caplog.text
    assert "proxy-private" not in repr(AccountInput(**fields))
    assert "proxy-private" not in repr(AccountEditInput(name="test", cron_expr="0 1 * * *", jitter_seconds=0, proxy_override=invalid))
    assert "proxy-private" not in repr(SiteInput(key="test", name="test", base_url="https://test.example", proxy_url=invalid))


def test_custom_site_backup_and_proxy_form_roundtrip_redacted(web):
    values = {"key": "proxy-site", "name": "Proxy site", "kind": "newapi", "base_url": "https://custom.example", "timezone": "UTC",
              "backup_urls_text": "https://backup.example,\n https://second.example\n", "proxy_url": "https://proxy-user:proxy-private@proxy.example:443"}
    response = post(web, "/sites", values)
    assert response.status_code == 200 and "https://backup.example" in response.text and "https://second.example" in response.text
    assert "https://proxy.example:443" in response.text and "proxy-private" not in response.text and "proxy-user" not in response.text
    submitted = web.sites.upsert_custom_site.call_args.args[0]
    assert submitted["backup_urls"] == ["https://backup.example", "https://second.example"]
    assert "backup_urls_text" not in submitted and submitted["proxy_url"] == values["proxy_url"]
    assert post(web, "/sites", {**values, "backup_urls_text": "http://invalid.example"}).status_code == 422
    assert post(web, "/sites", {**values, "proxy_url": "ftp://proxy-user:proxy-private@proxy.example"}).status_code == 422
    cleared = post(web, "/sites", {**values, "backup_urls_text": "", "proxy_url": "", "clear_proxy": "true"})
    assert cleared.status_code == 200
    site = next(item for item in web.sites.list_sites() if item["key"] == "proxy-site")
    assert site["proxy_url"] is None and site["backup_urls"] == ()


def test_trigger_all_filters_site_paused_and_manual_hold_and_renders_summary(web):
    first = add(web)["id"]
    paused = add(web)["id"]
    web.accounts.pause(paused)
    held = add(web)["id"]
    with web.factory() as session:
        account = session.get(AccountModel, held)
        account.manual_hold = True
        session.add(account)
        session.commit()
    web.accounts.create_account(name="other-site", site_key="anyrouter", credentials={"auth_type": "session"})
    page = web.client.get("/accounts")
    assert "全部立即签到" in page.text and "hx-disabled-elt=" in page.text and "正在执行全部签到" in page.text
    response = post(web, "/accounts/trigger-all", {"site_key": "agentrouter"})
    assert response.status_code == 202 and "批量签到已受理：共 1 个账号" in response.text
    assert 'id="batch-progress"' in response.text and '<tr' not in response.text and "<html" not in response.text and PRIVATE not in response.text
    submitted = web.checkin_spy.submit_batch.call_args.kwargs
    assert submitted["site_key"] == "agentrouter" and submitted["trigger"] == "manual"
    assert len(submitted["request_id"]) == 32
    web.checkin_spy.trigger_all.assert_not_called()
    job_id = response.headers["location"].split("/")[-1]
    final = web.client.portal.call(web.checkins.wait_batch, job_id)
    assert final["completed"] == 1 and final["status"] == "completed"
    progress = web.client.get(response.headers["location"])
    assert "签到任务已完成" in progress.text
    web.provider.assert_awaited_once()
    assert web.checkins.get_run_history(first)[0]["trigger"] == "manual"


def test_trigger_all_without_accounts_has_safe_empty_summary(web):
    response = post(web, "/accounts/trigger-all")
    assert response.status_code == 200 and "没有可执行的账号" in response.text
    web.checkin_spy.submit_batch.assert_called_once()
    assert web.checkin_spy.submit_batch.call_args.kwargs["site_key"] is None
    web.checkin_spy.trigger_all.assert_not_called()


def test_corrupt_credentials_recover_from_web_with_explicit_proxy_clear(web):
    identifier = add(web)["id"]
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        account.secret_cipher = b"damaged"
        session.add(account)
        session.commit()
    data = {"auth_type": "session", "cookie_input": "session=recovered"}
    assert post(web, f"/accounts/{identifier}/credentials", data).status_code == 422
    assert post(web, f"/accounts/{identifier}/credentials", {**data, "clear_proxy": "true"}).status_code == 200
    with web.factory() as session:
        account = session.get(AccountModel, identifier)
        assert web.box.decrypt(account.secret_cipher)["cookies"] == {"session": "recovered"}


def test_builtin_site_runtime_route_updates_proxy_logout_and_enabled_safely(web):
    from checkin_app.infra.models import SiteModel

    assert web.client.post("/sites/agentrouter/runtime", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert web.client.post("/sites/agentrouter/runtime").status_code == 403
    proxy = "http://site-user:proxy-private@proxy.example:8080"
    saved = post(web, "/sites/agentrouter/runtime", {"proxy_url": proxy, "logout_method": "POST", "enabled": "false"})
    assert saved.status_code == 200 and "站点运行设置已保存" in saved.text
    assert "http://proxy.example:8080" in saved.text and "proxy-private" not in saved.text and "site-user" not in saved.text
    with web.factory() as session:
        model = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
        assert model.to_spec(web.box).proxy_url == proxy
        assert model.logout_method == "POST" and model.enabled is False
    kept = post(web, "/sites/agentrouter/runtime", {"proxy_url": "", "logout_method": "GET", "enabled": "true"})
    assert kept.status_code == 200 and "http://proxy.example:8080" in kept.text
    cleared = post(web, "/sites/agentrouter/runtime", {"proxy_url": "", "clear_proxy": "true", "logout_method": "GET", "enabled": "true"})
    assert cleared.status_code == 200
    assert next(s for s in web.sites.list_sites() if s["key"] == "agentrouter")["proxy_url"] is None
    assert post(web, "/sites/missing/runtime", {"logout_method": "GET", "enabled": "true"}).status_code == 404
