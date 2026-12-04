"""No real browser/network: enforce the opt-in public WAF contract offline."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from checkin_app.providers.browser_fallback import (
    BrowserChallengeCookie, BrowserChallengeRequest, BrowserChallengeResult,
)
from checkin_app.providers.transport import AsyncSiteClient, ChallengeError, UntrustedOriginError
from checkin_app.providers.types import SiteSpec
from checkin_app.providers.waf.acw import COOKIE_NAME, challenge_cache

SITE = SiteSpec("browser-fixture", "Fixture", "agentrouter", "https://browser-fixture.test",
                backup_urls=("https://backup-fixture.test",), sign_in_path=None,
                waf_cookie_names=("acw_tc", "extra_guard"))
STRONG = "<html><title>Just a moment</title><script src='/cdn-cgi/challenge-platform/test'></script></html>"


@pytest.fixture(autouse=True)
def isolated_waf_cache():
    challenge_cache.clear()
    yield
    challenge_cache.clear()


@pytest.fixture
def disabled_node(monkeypatch):
    node = AsyncMock(return_value=(None, "disabled-fixture"))
    monkeypatch.setattr("checkin_app.providers.transport.solve_via_node", node)
    return node


class Solver:
    def __init__(self, cookies=None, origin=SITE.base_url, human=False):
        self.calls = []
        self.cookies = cookies or (BrowserChallengeCookie("cf_clearance", "browser-proof", "browser-fixture.test"),)
        self.origin, self.human = origin, human

    async def solve(self, request):
        self.calls.append(request)
        return BrowserChallengeResult(self.origin, self.cookies, self.human)


async def test_keep_waf_preserves_extra_known_cookies_but_never_authentication():
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ready")
    site = replace(SITE, waf_cookie_names=("acw_tc", "session", "auth_token", "extra_guard"))
    cookies = {"session": "old-account", "auth_token": "old-token", "refresh_token": "refresh",
               "acw_tc": "acw", COOKIE_NAME: "acw-v2", "cdn_sec_tc": "cdn", "cf_clearance": "cf",
               "extra_guard": "api-only", "unknown": "must-remove"}
    attrs = {name: {"domain": "browser-fixture.test", "host_only": True, "secure": True, "path": "/"}
             for name in cookies}
    attrs["extra_guard"]["path"] = "/api"
    async with AsyncSiteClient(site, cookies=cookies, cookie_attributes=attrs,
                               transport=httpx.MockTransport(handler)) as client:
        client.set_bearer_token("bearer-account")
        client.clear_cookies(keep_waf=True)
        assert set(client.dump_cookies()) == {"acw_tc", COOKIE_NAME, "cdn_sec_tc", "cf_clearance", "extra_guard"}
        assert client.dump_cookie_attributes()["extra_guard"]["path"] == "/api"
        assert client.dump_cookie_attributes()["cf_clearance"]["host_only"] is True
        await client.request("GET", "/", handle_waf=False)
        await client.request("GET", "/api/user/self", handle_waf=False)
        await client.request("GET", SITE.backup_urls[0] + "/api/user/self", handle_waf=False)
    assert "extra_guard=" not in seen[0].headers.get("cookie", "")
    assert "extra_guard=api-only" in seen[1].headers["cookie"]
    assert "cookie" not in seen[2].headers
    assert all("Authorization" not in r.headers and "old-account" not in r.headers.get("cookie", "") for r in seen)


async def test_default_has_no_browser_and_strong_challenge_fails_closed(disabled_node):
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler)) as client:
        assert client.browser_fallback is None
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert not any(t.waf_solved for t in client.traces)
    assert len(seen) == 1
    assert challenge_cache.get("browser-fixture.test", None) is None


async def test_browser_success_receives_no_account_credentials_and_verifies_public_get(disabled_node):
    seen = []
    solver = Solver()
    def handler(request):
        seen.append(request)
        if "cf_clearance=browser-proof" in request.headers.get("cookie", ""):
            return httpx.Response(200, text="ready", headers={"Set-Cookie": "session=new-anonymous; Path=/; Secure"})
        return httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver,
                               cookies={"session": "private-session"}) as client:
        client.set_bearer_token("private-bearer")
        result = await client.ensure_waf()
        assert result == {"cf_clearance": "browser-proof"}
        assert client.dump_cookies()["session"] == "private-session"
        assert client._bearer_token == "private-bearer"
        assert client.traces[-1].waf_solved
        assert "browser public GET" in client.traces[-1].note
    assert len(solver.calls) == 1 and len(seen) == 2
    contract = solver.calls[0]
    assert isinstance(contract, BrowserChallengeRequest)
    assert contract.url == SITE.base_url + "/"
    assert not hasattr(contract, "cookies") and not hasattr(contract, "headers")
    assert "private-session" not in repr(contract) and "private-bearer" not in repr(contract)
    assert seen[-1].method == "GET" and seen[-1].url.path == "/"
    assert "private-session" not in seen[-1].headers["cookie"]
    assert "authorization" not in seen[-1].headers and "new-api-user" not in seen[-1].headers
    assert challenge_cache.get("browser-fixture.test", None) == {"cf_clearance": "browser-proof"}


@pytest.mark.parametrize("path,method", [("/api/user/login", "POST"), ("/api/user/logout", "GET"), ("/api/oauth/github", "GET")])
async def test_browser_is_never_called_for_written_or_uncertain_actions(path, method, disabled_node):
    solver = Solver()
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver) as client:
        with pytest.raises(ChallengeError):
            await client.request(method, path)
    assert not solver.calls and len(seen) == 1


async def test_browser_cannot_prepare_after_any_submitted_write(disabled_node):
    solver = Solver()
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"success": True}) if request.method == "POST" else httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver) as client:
        await client.request("POST", SITE.login_api_path)
        with pytest.raises(ChallengeError):
            await client.ensure_waf(force=True)
    assert not solver.calls
    assert sum(r.method == "POST" for r in seen) == 1


async def test_generic_authenticated_get_does_not_implicitly_launch_browser(disabled_node):
    solver = Solver()
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(lambda r: httpx.Response(403, text=STRONG)),
                               browser_fallback=solver) as client:
        with pytest.raises(ChallengeError):
            await client.get_json(SITE.user_info_path, api_user="7")
    assert not solver.calls


@pytest.mark.parametrize("html", [
    "<div class='cf-turnstile'>human required</div>",
    "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script>",
    "<div class='g-recaptcha'>human required</div>",
    "<div class='nc-container'>slide required</div>",
])
async def test_captcha_is_never_automatically_solved(html, disabled_node):
    solver = Solver()
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(lambda r: httpx.Response(403, text=html)),
                               browser_fallback=solver) as client:
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
    assert not solver.calls
    disabled_node.assert_not_awaited()


@pytest.mark.parametrize("cookie", [
    BrowserChallengeCookie("session", "account", "browser-fixture.test"),
    BrowserChallengeCookie("auth_token", "account", "browser-fixture.test"),
    BrowserChallengeCookie("unknown", "value", "browser-fixture.test"),
    BrowserChallengeCookie("cf_clearance", "value", "external-fixture.test"),
    BrowserChallengeCookie("cf_clearance", "value", "test"),
    BrowserChallengeCookie("cf_clearance", "value", "browser-fixture.test", secure=False),
    BrowserChallengeCookie("cf_clearance", "value", "browser-fixture.test", path="not-a-path"),
    BrowserChallengeCookie("cf_clearance", "value", "browser-fixture.test", expires=1),
    BrowserChallengeCookie("cf_clearance", "value", "browser-fixture.test", expires=float("nan")),
    BrowserChallengeCookie("cf_clearance", "bad\r\nvalue", "browser-fixture.test"),
    BrowserChallengeCookie("cf_clearance", "x" * 8193, "browser-fixture.test"),
])
async def test_invalid_browser_cookie_result_is_atomic_and_never_used(cookie, disabled_node):
    solver = Solver((cookie,))
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver,
                               cookies={"session": "private-session"}) as client:
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert client.dump_cookies() == {"session": "private-session"}
        assert "x" * 8193 not in repr(client.traces)
    assert len(seen) == 1 and len(solver.calls) == 1
    assert challenge_cache.get("browser-fixture.test", None) is None


@pytest.mark.parametrize("origin,human", [("https://external-fixture.test", False), (SITE.base_url, True)])
async def test_browser_origin_and_human_required_are_not_accepted(origin, human, disabled_node):
    solver = Solver(origin=origin, human=human)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(lambda r: httpx.Response(403, text=STRONG)),
                               browser_fallback=solver) as client:
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert "cf_clearance" not in client.dump_cookies()


async def test_browser_timeout_is_bounded_cancelled_and_not_blindly_repeated(disabled_node):
    started, cancelled = asyncio.Event(), asyncio.Event()
    class Slow:
        calls = 0
        async def solve(self, request):
            self.calls += 1
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
    solver = Slow()
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(lambda r: httpx.Response(403, text=STRONG)),
                               browser_fallback=solver, browser_timeout=0.01) as client:
        for _ in range(2):
            with pytest.raises(ChallengeError):
                await client.ensure_waf(force=True)
    assert started.is_set() and cancelled.is_set() and solver.calls == 1


async def test_browser_verification_never_follows_redirect_or_caches_rejected_proof(disabled_node):
    seen = []
    solver = Solver()
    def handler(request):
        seen.append(request)
        if "cf_clearance" in request.headers.get("cookie", ""):
            return httpx.Response(302, headers={"Location": "https://external-fixture.test/steal"})
        return httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver) as client:
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert "cf_clearance" not in client.dump_cookies()
    assert len(seen) == 2 and {r.url.host for r in seen} == {"browser-fixture.test"}
    assert challenge_cache.get("browser-fixture.test", None) is None


async def test_browser_cookie_scope_does_not_widen_when_preserved_or_cached(disabled_node):
    seen = []
    solver = Solver((BrowserChallengeCookie("cf_clearance", "browser-proof", "browser-fixture.test"),
                     BrowserChallengeCookie("extra_guard", "api-proof", "browser-fixture.test", path="/api")))
    def handler(request):
        seen.append(request)
        if "cf_clearance" in request.headers.get("cookie", ""):
            return httpx.Response(200, text="ready")
        return httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver) as client:
        await client.ensure_waf()
        client.clear_cookies(keep_waf=True)
        assert client.dump_cookie_attributes()["extra_guard"]["path"] == "/api"
        await client.request("GET", "/")
        await client.request("GET", "/api/user/self")
    assert "extra_guard=" not in seen[-2].headers["cookie"]
    assert "extra_guard=api-proof" in seen[-1].headers["cookie"]
    assert challenge_cache.get("browser-fixture.test", None) == {"cf_clearance": "browser-proof"}


async def test_cache_does_not_smuggle_auth_cookies_even_if_site_config_lists_them():
    site = replace(SITE, waf_cookie_names=("session", "auth_token", "cf_clearance"))
    challenge_cache.put("browser-fixture.test", None, {"session": "wrong-account", "auth_token": "wrong-auth", "cf_clearance": "proof"})
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ready")
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        await client.ensure_waf()
        await client.request("GET", "/")
    assert seen[0].headers["cookie"] == "cf_clearance=proof"


async def test_untrusted_redirect_does_not_start_browser(disabled_node):
    solver = Solver()
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(lambda r: httpx.Response(302, headers={"Location": "https://external-fixture.test"})),
                               browser_fallback=solver) as client:
        with pytest.raises(UntrustedOriginError):
            await client.ensure_waf()
    assert not solver.calls


async def test_public_cookie_verification_timeout_restores_account_context(disabled_node):
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def handler(request):
        if "cf_clearance" not in request.headers.get("cookie", ""):
            return httpx.Response(403, text=STRONG)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=Solver(),
                               browser_timeout=0.01, cookies={"session": "private-session"}) as client:
        client.set_bearer_token("private-bearer")
        with pytest.raises(ChallengeError):
            await client.ensure_waf()
        assert client.dump_cookies() == {"session": "private-session"}
        assert client._bearer_token == "private-bearer"
    assert started.is_set() and cancelled.is_set()
    assert challenge_cache.get("browser-fixture.test", None) is None


async def test_expiring_browser_cookie_cannot_create_an_empty_preparation_cache(disabled_node):
    import time
    solver = Solver((BrowserChallengeCookie("cf_clearance", "browser-proof", "browser-fixture.test", expires=time.time() + 60),))
    def handler(request):
        return httpx.Response(200, text="ready") if "cf_clearance" in request.headers.get("cookie", "") else httpx.Response(403, text=STRONG)
    for _ in range(2):
        async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver) as client:
            assert await client.ensure_waf() == {"cf_clearance": "browser-proof"}
        assert challenge_cache.get("browser-fixture.test", None) is None
    assert len(solver.calls) == 2


async def test_concurrent_account_write_is_blocked_during_browser_preparation(disabled_node):
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []
    class WaitingSolver(Solver):
        async def solve(self, request):
            entered.set()
            await release.wait()
            return await super().solve(request)
    solver = WaitingSolver()
    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ready") if "cf_clearance" in request.headers.get("cookie", "") else httpx.Response(403, text=STRONG)
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), browser_fallback=solver) as client:
        task = asyncio.create_task(client.ensure_waf())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with pytest.raises(ChallengeError):
                await client.post_json(SITE.login_api_path, json={"username": "fixture"})
        finally:
            release.set()
            await task
    assert len(solver.calls) == 1
    assert not any(request.method == "POST" for request in seen)


@pytest.mark.parametrize("keep_waf", [False, True])
async def test_json_cookie_expiry_applies_to_session_and_preserved_waf(monkeypatch, keep_waf):
    import json
    import time
    from checkin_app.providers.session_codec import parse_session_input
    expiry = time.time() + 60
    state = parse_session_input(json.dumps([
        {"name": "session", "value": "private-session", "domain": "browser-fixture.test", "path": "/api",
         "secure": True, "expires": expiry, "httpOnly": True, "sameSite": "lax"},
        {"name": "cf_clearance", "value": "waf-proof", "domain": "browser-fixture.test", "path": "/", "expires": expiry},
        {"name": "obsolete", "value": "expired", "domain": "browser-fixture.test", "expires": 1},
    ]))
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ready")
    async with AsyncSiteClient(SITE, cookies=state.cookies, cookie_attributes=state.cookie_attributes,
                               transport=httpx.MockTransport(handler)) as client:
        attrs = client.dump_cookie_attributes()["session"]
        assert attrs["expires"] == expiry and attrs["httponly"] is True and attrs["samesite"] == "lax"
        assert client._cacheable_challenge(SITE.base_url) == {}
        await client.request("GET", SITE.user_info_path, handle_waf=False)
        assert "session=private-session" in seen[-1].headers["cookie"]
        assert "obsolete=" not in seen[-1].headers["cookie"]
        if keep_waf:
            client.clear_cookies(keep_waf=True)
            assert client.dump_cookies() == {"cf_clearance": "waf-proof"}
        monkeypatch.setattr("checkin_app.providers.transport.time.time", lambda: expiry + 1)
        await client.request("GET", SITE.user_info_path, handle_waf=False)
        assert "cookie" not in seen[-1].headers
        assert client.dump_cookies() == {} and client.dump_cookie_attributes() == {}


@pytest.mark.parametrize("expires", [True, float("nan"), float("inf"), "not-an-http-date"])
async def test_invalid_imported_cookie_expiry_fails_without_exposing_value(expires):
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        with pytest.raises(ValueError) as error:
            client.set_cookies({"session": "private-cookie-value"}, {"session": {"expires": expires}})
        assert "private-cookie-value" not in str(error.value)


@pytest.mark.parametrize("attrs", [{"expires": 0}, {"expires": 1}, {"expires": "Thu, 01 Jan 1970 00:00:00 GMT"}, {"max-age": 0}])
async def test_expired_import_replaces_and_removes_an_old_cookie_instead_of_sending_it(attrs):
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ready")
    async with AsyncSiteClient(SITE, cookies={"session": "old-private"}, transport=httpx.MockTransport(handler)) as client:
        client.set_cookies({"session": "expired-private"}, {"session": attrs})
        await client.request("GET", SITE.user_info_path, handle_waf=False)
        assert "cookie" not in seen[-1].headers and client.dump_cookies() == {}


@pytest.mark.parametrize("expiry", [-1, None])
async def test_session_expiry_markers_remain_session_cookies(expiry):
    async with AsyncSiteClient(SITE, cookies={"session": "private-session"},
                               cookie_attributes={"session": {"expires": expiry}},
                               transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        assert client.dump_cookies() == {"session": "private-session"}
        assert "expires" not in client.dump_cookie_attributes()["session"]
