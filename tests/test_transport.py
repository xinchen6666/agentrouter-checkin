"""D-03/D-06/D-09：离线验证异步传输的凭据边界与重试语义。"""

from unittest.mock import AsyncMock

import httpx
import pytest

from checkin_app.providers.transport import AsyncSiteClient, ChallengeError, TimeoutUnconfirmed, UntrustedOriginError
from checkin_app.providers.types import SiteSpec


def site() -> SiteSpec:
    return SiteSpec("demo", "demo", "newapi", "https://main.test", backup_urls=("https://backup.test",))


async def test_main_timeout_fails_over_to_backup():
    # D-09：主域 GET 超时立即切换明确备用域，后续请求沿用可用域。
    seen = []
    async def handler(request):
        seen.append(request)
        if request.url.host == "main.test":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, json={"success": True})
    async with AsyncSiteClient(site(), cookies={"session": "protected"}, transport=httpx.MockTransport(handler)) as client:
        response = await client.request("GET", "/api/user/self")
        assert response.status_code == 200
        assert client.base_url == "https://backup.test"
        assert len(client.traces) == 2
        assert "failover" in client.traces[0].note
        assert seen[1].headers["cookie"] == "session=protected"
    assert [request.url.host for request in seen] == ["main.test", "backup.test"]


async def test_external_request_and_redirect_never_receive_cookie():
    # D-03：恶意 Location 和绝对 URL 均在网络调用之前拒绝。
    seen = []
    async def handler(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.test/steal"})
    async with AsyncSiteClient(site(), cookies={"session": "protected"}, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UntrustedOriginError):
            await client.request("GET", "https://evil.test/")
        assert not seen
        with pytest.raises(UntrustedOriginError):
            await client.request("GET", "/api/user/self")
    assert len(seen) == 1
    assert seen[0].url.host == "main.test"


async def test_cookie_domain_path_secure_and_set_cookie_preserved():
    # D-03：明确 domain 的 Cookie 不跨备域；/api Cookie 不发送给首页。
    seen = []
    async def handler(request):
        seen.append(request)
        headers = {"Set-Cookie": "session=new-private; Domain=main.test; Path=/api; Secure; HttpOnly"} if request.url.path == "/api/login" else {}
        return httpx.Response(200, json={"success": True}, headers=headers)
    async with AsyncSiteClient(site(), cookies={"session": "protected"}, cookie_attributes={"session": {"domain": "main.test", "path": "/api", "secure": True}}, transport=httpx.MockTransport(handler)) as client:
        await client.request("GET", "/")
        await client.request("GET", "/api/user/self")
        await client.request("GET", "https://backup.test/api/user/self")
        await client.request("GET", "https://main.test/api/login")
        assert client.dump_cookies()["session"] == "new-private"
        assert client.dump_cookie_attributes()["session"]["path"] == "/api"
    assert "cookie" not in seen[0].headers
    assert seen[1].headers["cookie"] == "session=protected"
    assert "cookie" not in seen[2].headers


async def test_post_timeout_is_never_retried_or_failed_over():
    # D-06：写操作超时必须抛未确认异常，不能切备域重新登录/签到。
    seen = []
    async def handler(request):
        seen.append(request)
        raise httpx.ReadTimeout("echo password-private", request=request)
    async with AsyncSiteClient(site(), transport=httpx.MockTransport(handler), retries=4) as client:
        with pytest.raises(TimeoutUnconfirmed):
            await client.request("POST", "/api/user/login", json={"password": "password-private"})
        assert len(client.traces) == 1
        assert "password-private" not in repr(client.traces)
    assert len(seen) == 1


async def test_429_exponential_backoff_only_get(monkeypatch):
    # D-06：只有幂等 GET 退避重发，POST 429 只返回一次。
    sleep = AsyncMock()
    monkeypatch.setattr("checkin_app.providers.transport.asyncio.sleep", sleep)
    attempts = []
    async def handler(request):
        attempts.append(request.method)
        if request.method == "POST" or len(attempts) <= 2:
            return httpx.Response(429)
        return httpx.Response(200)
    async with AsyncSiteClient(site(), transport=httpx.MockTransport(handler), backoff=0.25) as client:
        assert (await client.request("GET", "/")).status_code == 200
        assert (await client.request("POST", "/api/user/sign_in")).status_code == 429
    assert [call.args[0] for call in sleep.await_args_list] == [0.25, 0.5]
    assert attempts == ["GET", "GET", "GET", "POST"]


async def test_trace_redacts_response_echo_and_set_cookie():
    async def handler(request):
        return httpx.Response(200, json={"password": "pass-private", "message": "pass-private session-private"}, headers={"Set-Cookie": "session=session-private; Path=/"})
    async with AsyncSiteClient(site(), transport=httpx.MockTransport(handler)) as client:
        await client.request("POST", "/api/user/login", json={"password": "pass-private"})
        assert "pass-private" not in client.traces[0].snippet
        assert "session-private" not in client.traces[0].snippet
        assert client.traces[0].elapsed_ms >= 0


async def test_post_challenge_does_not_replay_write():
    # D-06：POST 收到挑战页也禁止自动求解后重发。
    seen = []
    async def handler(request):
        seen.append(request)
        return httpx.Response(200, text='<script>var arg1="abcdef0123456789";</script>')
    async with AsyncSiteClient(site(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChallengeError):
            await client.request("POST", "/api/user/sign_in")
    assert len(seen) == 1


async def test_oauth_callback_get_is_not_idempotent():
    # D-06：OAuth GET 回调可发奖，不能仅凭 GET 方法自动重试。
    seen = []
    async def handler(request):
        seen.append(request)
        raise httpx.ReadTimeout("timeout", request=request)
    async with AsyncSiteClient(site(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TimeoutUnconfirmed):
            await client.request("GET", "/api/oauth/github?code=private-code&state=private-state")
        assert "private-code" not in client.traces[0].url
        assert "private-state" not in client.traces[0].url
    assert len(seen) == 1
