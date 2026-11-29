"""D-02/D-05/D-06：NewAPI 响应判定与证据隔离回归。"""

from datetime import datetime, UTC

import httpx
import pytest

from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.registry import run_checkin
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import CheckinStatus, CredentialBundle, SiteSpec

SITE = SiteSpec("newapi", "NewAPI", "newapi", "https://newapi.test")


@pytest.mark.parametrize("http_status, payload, text, expected", [
    (200, {"success": True, "message": "ok"}, None, CheckinStatus.SUCCESS),
    (200, {"ret": 1}, None, CheckinStatus.SUCCESS),
    (200, {"code": 0}, None, CheckinStatus.SUCCESS),
    (200, {"success": False, "message": "今日已签到"}, None, CheckinStatus.ALREADY),
    (200, {"success": True, "message": "already signed"}, None, CheckinStatus.ALREADY),
    (500, None, "<html>success</html>", CheckinStatus.UNVERIFIED),
    (500, None, '<script>var arg1="abcdef0123456789";</script>', CheckinStatus.UNVERIFIED),
    (500, {"success": True}, None, CheckinStatus.UNVERIFIED),
    (500, {"message": "今日已签到"}, None, CheckinStatus.UNVERIFIED),
    (200, None, "success", CheckinStatus.UNVERIFIED),
    (200, [], None, CheckinStatus.UNVERIFIED),
    (200, {"success": False, "code": 0}, None, CheckinStatus.FAILED),
])
async def test_signin_http_json_matrix(http_status, payload, text, expected):
    # D-02：非 2xx 全失败，HTML 包含 success 也不可判成功。
    async def handler(request):
        return httpx.Response(http_status, text=text) if text is not None else httpx.Response(http_status, json=payload)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler)) as client:
        status, _, http_code = await NewAPIProvider(SITE).sign_in(client, api_user="7")
    assert status == expected
    assert http_code == http_status


@pytest.mark.parametrize("action_status, today, expected", [(200, True, CheckinStatus.SUCCESS), (200, False, CheckinStatus.UNVERIFIED), (500, True, CheckinStatus.ALREADY)])
async def test_checkin_never_upgrades_failure_from_balance(action_status, today, expected):
    # D-02/D-05：余额增加不把失败接口升级成功；动作受理与流水分别记证据。
    calls = []
    balance_calls = [0]
    async def handler(request):
        calls.append(request)
        if request.url.path == "/api/user/self":
            balance_calls[0] += 1
            return httpx.Response(200, json={"success": True, "data": {"id": 7, "quota": balance_calls[0] * 500000, "used_quota": 0}})
        if request.url.path == "/api/user/sign_in":
            return httpx.Response(action_status, json={"success": True})
        if request.url.path == "/api/log/self":
            items = [{"created_at": int(datetime.now(UTC).timestamp()), "type": 4, "quota": 500000}] if today else []
            return httpx.Response(200, json={"success": True, "data": {"items": items}})
        raise AssertionError(request.url)
    outcome = await run_checkin(SITE, CredentialBundle("session", cookies={"session": "private"}), transport=httpx.MockTransport(handler))
    assert outcome.status == expected
    assert outcome.balance_delta == 1.0
    assert outcome.verification.balance_delta == 1.0
    assert outcome.verification.action_accepted == (action_status == 200)
    assert outcome.verification.log_confirmed_today == today


async def test_timeout_queries_log_without_second_signin():
    # D-06：签到 POST 超时后，只读查询；不在同一次执行补发。
    posts = []
    async def handler(request):
        if request.method == "POST":
            posts.append(request)
            raise httpx.ReadTimeout("timeout", request=request)
        if request.url.path == "/api/user/self":
            return httpx.Response(200, json={"success": True, "data": {"id": 7, "quota": 500000}})
        return httpx.Response(200, json={"success": True, "data": {"items": []}})
    outcome = await run_checkin(SITE, CredentialBundle("session", cookies={"session": "private"}), transport=httpx.MockTransport(handler))
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert len(posts) == 1


async def test_expired_session_requires_manual():
    outcome = await run_checkin(SITE, CredentialBundle("session", cookies={"session": "private"}), transport=httpx.MockTransport(lambda request: httpx.Response(401)))
    assert outcome.status == CheckinStatus.MANUAL_REQUIRED
