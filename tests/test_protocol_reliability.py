"""Production protocol regressions, including the useful legacy PoC scenarios.

PoC coverage mapping: WAF solve/literal/permutation/xor/key (test_waf_acw),
password login, already, business failure vs balance, expired session, WAF GET,
write challenge and custom units (this file + test_newapi); unsafe OAuth PoC
assumptions are replaced by manual-import and no-external-forwarding assertions.
No test imports poc or reference, and all ledger dates are explicit fixtures.
"""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.registry import run_checkin
from checkin_app.providers.transport import AsyncSiteClient, ChallengeError, WriteUncertain
from checkin_app.providers.types import CredentialBundle, CheckinStatus, SessionState, SiteSpec
from checkin_app.providers.waf.acw import COOKIE_NAME, challenge_cache, solve_via_node

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
SITE = SiteSpec("offline", "Offline", "newapi", "https://offline.example")
CREDS = CredentialBundle("session", cookies={"session": "offline-session"})


def user(quota=500000):
    return {"success": True, "data": {"id": 42, "quota": quota}}


def logs(day=NOW):
    return {"success": True, "data": {"items": [{"created_at": day.timestamp(), "type": 4, "quota": 500000}]}}


@pytest.mark.parametrize("failure", ["500", "html", "array", "read", "protocol"])
@pytest.mark.parametrize("ledger", ["today", "empty", "unavailable"])
async def test_uncertain_write_queries_ledger_once_without_replay(failure, ledger):
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.path == SITE.sign_in_path:
            if failure == "read":
                raise httpx.ReadError("offline-password offline-session", request=request)
            if failure == "protocol":
                raise httpx.RemoteProtocolError("offline-password offline-session", request=request)
            return {"500": httpx.Response(500, text="offline-session"),
                    "html": httpx.Response(200, text="<html>unknown</html>"),
                    "array": httpx.Response(200, json=[])}[failure]
        if request.url.path == SITE.user_info_path:
            return httpx.Response(200, json=user())
        if ledger == "unavailable":
            return httpx.Response(503)
        return httpx.Response(200, json=logs() if ledger == "today" else {"success": True, "data": {"items": []}})
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), backoff=0) as client:
        outcome = await NewAPIProvider(SITE, clock=lambda: NOW).checkin(client, CREDS)
    assert outcome.status == (CheckinStatus.ALREADY if ledger == "today" else CheckinStatus.UNVERIFIED)
    assert outcome.verification.write_uncertain
    assert len([r for r in requests if r.method == "POST"]) == 1
    assert "offline-session" not in outcome.message + repr(outcome.traces)
    assert outcome.verification.business_date == ("2026-11-29" if ledger == "today" else None)


@pytest.mark.parametrize("method,path", [("POST", "/api/user/sign_in"), ("GET", "/api/oauth/github?code=offline"), ("GET", "/api/user/logout")])
async def test_transport_never_replays_side_effect_get_or_post_on_protocol_error(method, path):
    seen = []
    def handler(request):
        seen.append(request)
        raise httpx.RemoteProtocolError("private-value", request=request)
    async with AsyncSiteClient(replace(SITE, backup_urls=("https://backup.example",)), transport=httpx.MockTransport(handler), retries=10) as client:
        with pytest.raises(WriteUncertain, match="结果未确认"):
            await client.request(method, path, idempotent=False)
    assert len(seen) == 1


async def test_explicit_business_rejection_cannot_be_overruled_by_balance_or_ledger():
    balances = 0
    def handler(request):
        nonlocal balances
        if request.url.path == SITE.user_info_path:
            balances += 1
            return httpx.Response(200, json=user(balances * 500000))
        if request.method == "POST":
            return httpx.Response(200, json={"success": False, "message": "明确业务拒绝"})
        return httpx.Response(200, json=logs())
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler)) as client:
        outcome = await NewAPIProvider(SITE, clock=lambda: NOW).checkin(client, CREDS)
    assert outcome.status == CheckinStatus.FAILED and outcome.balance_delta == 1
    assert outcome.verification.log_confirmed_today is True


async def test_explicit_write_credential_rejection_stays_manual_even_with_ledger():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(401)
        return httpx.Response(200, json=user() if request.url.path == SITE.user_info_path else logs())
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler)) as client:
        outcome = await NewAPIProvider(SITE, clock=lambda: NOW).checkin(client, CREDS)
    assert outcome.status == CheckinStatus.MANUAL_REQUIRED


@pytest.mark.parametrize("get_status,post_status", [(200, None), (405, 200), (404, 200), (401, None)])
async def test_old_session_second_run_logout_get_and_definite_route_fallback(get_status, post_status):
    site = replace(SITE, kind="agentrouter", sign_in_path=None)
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.path == site.logout_api_path:
            return httpx.Response(get_status if request.method == "GET" else post_status, json={"success": True})
        if request.url.path == site.login_api_path:
            assert "session=" not in request.headers.get("cookie", "")
            return httpx.Response(200, json={"success": True, "data": {"id": 42}}, headers={"Set-Cookie": "session=rolled; Path=/; Secure"})
        return httpx.Response(200, json=user() if request.url.path == site.user_info_path else logs())
    creds = CredentialBundle("password", username="offline", password="offline-password")
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        first = await AgentRouterProvider(site, clock=lambda: NOW).checkin(client, creds)
    assert first.updated_session.verified
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        second = await AgentRouterProvider(site, clock=lambda: NOW).checkin(client, creds, first.updated_session)
    assert second.status == CheckinStatus.SUCCESS
    logout = [r for r in requests if r.url.path == site.logout_api_path]
    assert [r.method for r in logout] == (["GET", "POST"] if post_status else ["GET"])
    assert logout[0].headers["cookie"] == "session=rolled"
    assert not any(r.url.path == "/api/user/sign_in" for r in requests)


@pytest.mark.parametrize("failure", ["timeout", "protocol", "500", "unparseable", "rejected"])
async def test_logout_uncertain_or_rejected_never_clears_session_and_logs_in(failure):
    site = replace(SITE, kind="agentrouter", sign_in_path=None)
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path == site.logout_api_path:
            if failure == "timeout":
                raise httpx.ReadTimeout("offline-session", request=request)
            if failure == "protocol":
                raise httpx.RemoteProtocolError("offline-session", request=request)
            return httpx.Response(500 if failure == "500" else 200,
                                  text="invalid" if failure == "unparseable" else '{"success":false}')
        if request.url.path == site.user_info_path:
            return httpx.Response(401)  # expired old-session baseline is optional
        assert request.url.path == site.checkin_log_path
        return httpx.Response(503)
    creds = CredentialBundle("password", username="offline", password="offline-password", cookies={"session": "offline-session"})
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        outcome = await AgentRouterProvider(site, clock=lambda: NOW).checkin(client, creds)
        assert client.dump_cookies()["session"] == "offline-session"
    assert outcome.status == (CheckinStatus.FAILED if failure == "rejected" else CheckinStatus.UNVERIFIED)
    assert len([r for r in seen if r.url.path == site.logout_api_path]) == 1
    assert all(r.url.path != site.login_api_path for r in seen)


async def test_waf_wrong_canonical_forces_real_node_then_caches_only_accepted(monkeypatch):
    challenge_cache.clear()
    site = replace(SITE, waf_cookie_names=(COOKIE_NAME,))
    html = f"<script>var arg1='0123456789ABCDEF0123456789ABCDEF01234567';document.cookie='{COOKIE_NAME}'+'='+('b'.repeat(40))+'; path=/';</script>"
    seen, nodes = [], []
    async def node(body):
        nodes.append(body)
        return await solve_via_node(body)
    monkeypatch.setattr("checkin_app.providers.transport.solve_via_node", node)
    def handler(request):
        cookie = request.headers.get("cookie", "")
        seen.append(cookie)
        if f"{COOKIE_NAME}=" + "b" * 40 in cookie:
            return httpx.Response(200, text="accepted")
        assert challenge_cache.get("offline.example", None) is None
        return httpx.Response(200, text=html)
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        response = await client.request("GET", "/")
        assert response.text == "accepted"
        assert not client.traces[0].waf_solved and "rejected" in client.traces[0].note
        assert client.traces[1].waf_solved and "accepted" in client.traces[1].note
    assert len(seen) == 3 and len(nodes) == 1
    assert seen[1] != seen[2]
    assert challenge_cache.get("offline.example", None) == {COOKIE_NAME: "b" * 40}
    challenge_cache.clear()


async def test_waf_rejection_has_finite_rounds_and_never_caches_bad_value(monkeypatch):
    challenge_cache.clear()
    site = replace(SITE, waf_cookie_names=(COOKIE_NAME,))
    html = "<script>var arg1='0123456789ABCDEF0123456789ABCDEF01234567';</script>"
    node = AsyncMock(return_value=("c" * 40, "node"))
    monkeypatch.setattr("checkin_app.providers.transport.solve_via_node", node)
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, text=html)
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert not any(t.waf_solved for t in client.traces)
    assert len(seen) == 3 and node.await_count == 1
    assert challenge_cache.get("offline.example", None) is None


async def test_password_login_custom_units_and_confirmed_ledger_replace_old_poc():
    site = replace(SITE, quota_per_unit=1_000_000)
    self_count = 0
    def handler(request):
        nonlocal self_count
        if request.url.path == site.login_api_path:
            return httpx.Response(200, json={"success": True, "data": {"id": 42}}, headers={"Set-Cookie": "session=fresh; Path=/; Secure"})
        if request.url.path == site.user_info_path:
            self_count += 1
            return httpx.Response(200, json=user(2_000_000 if self_count == 1 else 2_500_000))
        if request.url.path == site.sign_in_path:
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(200, json=logs())
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        outcome = await NewAPIProvider(site, clock=lambda: NOW).checkin(client, CredentialBundle("password", username="offline", password="fake"))
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.balance_before.quota == 2 and outcome.balance_after.quota == 2.5
    assert outcome.balance_delta == 0.5 and outcome.verification.reward_confirmed == 0.5
    assert outcome.updated_session.cookies == {"session": "fresh"}


@pytest.mark.parametrize("status", [403, 500])
async def test_challenge_then_plain_rejection_never_caches_candidate(status):
    challenge_cache.clear()
    site = replace(SITE, waf_cookie_names=(COOKIE_NAME,))
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, text=f'<script>document.cookie="{COOKIE_NAME}=abcdef0123456789";</script>')
        return httpx.Response(status, text="<html>request refused</html>")
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert COOKIE_NAME not in client.dump_cookies()
        assert not any(t.waf_solved for t in client.traces)
    assert len(calls) == 2 and challenge_cache.get("offline.example", None) is None


@pytest.mark.parametrize("kind", ["newapi", "agentrouter"])
async def test_oauth_credentials_require_manual_import_without_external_requests(kind):
    requests = []
    def handler(request):
        requests.append(request)
        raise AssertionError("must not use third-party credentials")
    result = await run_checkin(replace(SITE, kind=kind), CredentialBundle("oauth_github", github_session="offline-github"), transport=httpx.MockTransport(handler))
    assert result.status == CheckinStatus.MANUAL_REQUIRED and not requests
