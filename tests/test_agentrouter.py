"""D-01/D-06/D-10/D-11：邮箱重登与五态判定离线链路。"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.registry import run_checkin
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import CheckinStatus, CredentialBundle, SiteSpec

SITE = SiteSpec("agent", "Agent", "agentrouter", "https://agent.test", sign_in_path=None)
CREDS = CredentialBundle("password", username="email@example.test", password="private-passphrase")


def today_log(*, yesterday=False, reward=True):
    date = datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=1 if yesterday else 0)
    item = {"created_at": int(date.timestamp()), "type": 4}
    if reward:
        item["quota"] = 12_500_000
    return item


def handler_for(*, log=None, checked_in=False, quotas=(12_500_000,), login_status=200, login_success=True, log_unavailable=False):
    calls = []
    quota_index = [0]
    async def handler(request):
        calls.append(request)
        if request.url.path == "/api/user/logout":
            return httpx.Response(200, json={"success": True}, headers={"Set-Cookie": "session=; Max-Age=0; Path=/"})
        if request.url.path == "/api/user/login":
            return httpx.Response(login_status, json={"success": login_success, "message": "密码错误" if not login_success else "", "data": {"id": 7, "checked_in": checked_in}}, headers={"Set-Cookie": "session=fresh-private; Path=/; Secure"})
        if request.url.path == "/api/user/self":
            quota = quotas[min(quota_index[0], len(quotas)-1)]
            quota_index[0] += 1
            return httpx.Response(200, json={"success": True, "data": {"id": 7, "quota": quota, "used_quota": 0}})
        if request.url.path == "/api/log/self":
            assert request.url.params["type"] in {"4", "0"}
            if log_unavailable:
                return httpx.Response(503)
            return httpx.Response(200, json={"success": True, "data": {"items": log or []}})
        raise AssertionError(f"unexpected {request.method} {request.url}")
    return handler, calls


async def test_yesterday_log_cannot_confirm_today():
    # D-01：昨日 type=4 非空仍必须为 UNVERIFIED。
    handler, _ = handler_for(log=[today_log(yesterday=True)])
    outcome = await run_checkin(SITE, CREDS, transport=httpx.MockTransport(handler))
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is False
    assert outcome.verification.reward_confirmed is None


async def test_logout_before_clean_password_login():
    # D-10：只读旧余额后 logout；登录不能带旧 session 或旧 api_user。
    handler, calls = handler_for(log=[today_log()])
    creds = CredentialBundle("password", username="email@example.test", password="private-passphrase", cookies={"session": "old-private"}, api_user="7")
    outcome = await run_checkin(SITE, creds, transport=httpx.MockTransport(handler))
    assert outcome.status == CheckinStatus.SUCCESS
    assert [request.url.path for request in calls[:3]] == ["/api/user/self", "/api/user/logout", "/api/user/login"]
    assert calls[0].headers["cookie"] == "session=old-private"
    assert "cookie" not in calls[2].headers
    assert "new-api-user" not in calls[2].headers
    assert outcome.balance_before.quota == 25
    assert outcome.updated_session.verified
    assert outcome.updated_session.cookies["session"] == "fresh-private"


async def test_zero_quota_delayed_reread(monkeypatch):
    # D-11：0 额度延迟 3 秒且只重读一次，随后有正常额度与流水才成功。
    sleep = AsyncMock()
    monkeypatch.setattr("checkin_app.providers.agentrouter.asyncio.sleep", sleep)
    handler, calls = handler_for(log=[today_log()], quotas=(0, 12_500_000))
    outcome = await run_checkin(SITE, CREDS, transport=httpx.MockTransport(handler))
    assert outcome.status == CheckinStatus.SUCCESS
    assert sum(request.url.path == "/api/user/self" for request in calls) == 2
    sleep.assert_awaited_once_with(3)
    assert outcome.extra["zero_quota_rechecked"]


async def test_zero_quota_display_issue_cannot_erase_confirmed_ledger(monkeypatch):
    # 流水已确认时保留签到成功；余额展示零与确认奖励分开。
    monkeypatch.setattr("checkin_app.providers.agentrouter.asyncio.sleep", AsyncMock())
    handler, calls = handler_for(log=[today_log()], quotas=(0, 0))
    outcome = await run_checkin(SITE, CREDS, transport=httpx.MockTransport(handler))
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.extra["zero_quota_unresolved"]
    assert outcome.balance_after.raw_quota == 0
    assert outcome.verification.reward_confirmed == 25
    assert len([request for request in calls if request.url.path == "/api/user/self"]) == 2


@pytest.mark.parametrize("options, expected", [
    ({"log": [today_log()]}, CheckinStatus.SUCCESS),
    ({"log": [], "checked_in": True}, CheckinStatus.UNVERIFIED),
    ({"log_unavailable": True}, CheckinStatus.UNVERIFIED),
    ({"login_status": 503}, CheckinStatus.UNVERIFIED),
    ({"login_success": False}, CheckinStatus.MANUAL_REQUIRED),
])
async def test_five_status_matrix(options, expected):
    # D-01/D-05/D-10：流水、checked_in、未确认、临时错误、凭据错误五态分开。
    handler, _ = handler_for(**options)
    outcome = await run_checkin(SITE, CREDS, transport=httpx.MockTransport(handler))
    assert outcome.status == expected
    if options.get("checked_in"):
        assert outcome.verification.login_checked_in is True
        assert outcome.extra["login_checked_in"] is True


async def test_login_timeout_queries_log_without_repost():
    # D-06：登录超时后先查流水，未确认时不能自动重发 POST。
    calls = []
    async def handler(request):
        calls.append(request)
        if request.method == "POST":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, json={"success": True, "data": {"items": []}})
    outcome = await run_checkin(SITE, CREDS, transport=httpx.MockTransport(handler))
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert [request.url.path for request in calls] == ["/api/user/login", "/api/log/self", "/api/log/self"]
    assert sum(request.method == "POST" for request in calls) == 1


async def test_site_timezone_day_boundary():
    # D-01：UTC 昨日 23:30 在上海已是今日，必须按站点时区比对。
    now = datetime(2026, 11, 29, 0, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    stamp = datetime(2026, 11, 28, 16, 10, tzinfo=ZoneInfo("UTC")).timestamp()
    async def handler(request):
        return httpx.Response(200, json={"success": True, "data": {"items": [{"created_at": stamp, "type": 4}]}})
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler)) as client:
        assert await AgentRouterProvider(SITE).checkin_log_today(client, api_user="7", now=now) is True
