"""Stage 0 probes use MockTransport exclusively; no VPS credentials or network."""
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from checkin_app.providers.waf.acw import COOKIE_NAME, challenge_cache
from scripts.verify_links import main, verify_links

NOW = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
EMAIL = "private-email@example.test"
PASSWORD = "private-login-passphrase"
IMPORTED = "private-imported-session"
ROLLED = "private-server-session"
PROXY_PASSWORD = "private-proxy-passphrase"
ENV = {"VERIFY_AGENTROUTER_EMAIL": EMAIL, "VERIFY_AGENTROUTER_PASSWORD": PASSWORD,
       "VERIFY_ANYROUTER_COOKIE": f"Cookie: session={IMPORTED}; api_user=42"}


def assert_private(report, caplog=None):
    text = json.dumps(report, ensure_ascii=False)
    for secret in (EMAIL, PASSWORD, IMPORTED, ROLLED, PROXY_PASSWORD, "private-binding-code"):
        assert secret not in text
        if caplog is not None:
            assert secret not in caplog.text
    assert "Set-Cookie" not in text and "<script" not in text


def handler(seen, *, log_day=NOW, sign_status=200, login_success=True, timeout_phase=None, balance_increase=False):
    def respond(request):
        seen.append(request)
        path = request.url.path
        if request.method == "POST" and path.endswith("/" + str(timeout_phase)):
            raise httpx.ReadTimeout(f"{PASSWORD} {ROLLED} {PROXY_PASSWORD}", request=request)
        if path == "/":
            return httpx.Response(200, text=f"<html>{PASSWORD} {ROLLED}</html>")
        if path == "/api/status":
            return httpx.Response(200, json={"success": True, "message": PASSWORD,
                                             "data": {"secret": ROLLED, "binding_code": "private-binding-code"}})
        if path == "/api/user/logout":
            return httpx.Response(200, json={"success": True})
        if path == "/api/user/login":
            assert request.url.host == "ps.air-outer.com"
            assert json.loads(request.content) == {"username": EMAIL, "password": PASSWORD}
            assert "session=" not in request.headers.get("Cookie", "")
            return httpx.Response(200, json={"success": login_success, "message": PASSWORD if login_success else "密码错误 " + PASSWORD,
                                             "data": {"id": 42, "checked_in": False, "token": ROLLED}},
                                  headers={"Set-Cookie": f"session={ROLLED}; Path=/; Secure; HttpOnly"})
        if path == "/api/user/self":
            if "session=" not in request.headers.get("Cookie", ""):
                return httpx.Response(401, json={"success": False, "message": PASSWORD})
            quota = 25000000 if balance_increase and any(r.method == "POST" and r.url.host == request.url.host for r in seen) else 12500000
            return httpx.Response(200, json={"success": True, "data": {"id": 42, "quota": quota, "email": EMAIL}})
        if path == "/api/user/sign_in":
            assert request.url.host == "anyrouter.top" and IMPORTED in request.headers["Cookie"]
            assert request.headers["new-api-user"] == "42"
            if sign_status != 200:
                return httpx.Response(sign_status, text=f"<html>{PASSWORD} {IMPORTED}</html>")
            return httpx.Response(200, json={"success": True, "message": PASSWORD})
        if path == "/api/log/self":
            if request.url.host == "ps.air-outer.com":
                assert request.url.params["type"] in {"4", "0"}
            else:
                assert request.url.params["type"] == "4"
            assert request.url.params["p"] == "1" and request.url.params["page_size"] == "100"
            items = [
                {"type": 4, "created_at": log_day.timestamp(), "quota": 12500000, "content": PASSWORD},
                {"type": 2, "created_at": NOW.timestamp(), "quota": 99999999, "content": IMPORTED},
                {"type": 1, "created_at": NOW.timestamp(), "quota": 12500000, "content": "充值成功，增加额度 ＄25.000000 额度"},
            ]
            # A complete ledger fixture follows the API's newest-first contract;
            # an unordered fallback correctly stays unknown in pagination tests.
            return httpx.Response(200, json={"success": True, "data": {"items": sorted(items, key=lambda item: item["created_at"], reverse=True)}})
        raise AssertionError("Unexpected probe path")
    return respond


async def test_default_public_probes_are_credential_free_and_report_is_whitelisted(caplog):
    seen = []
    report = await verify_links(environ={}, transport=httpx.MockTransport(handler(seen)), now=NOW)
    assert report["mode"] == "public-only" and len(report["public"]) == 3
    assert {item["origin"] for item in report["public"]} == {"https://anyrouter.top", "https://ps.air-outer.com", "https://agentrouter.org"}
    assert len(seen) == 9 and all(request.method == "GET" and "Cookie" not in request.headers for request in seen)
    assert all(item["reachable"] for item in report["public"])
    assert all(step["tls"] == "verified" for item in report["public"] for step in item["steps"])
    assert all(item["status"] == "skipped" for item in report["authenticated"])
    assert_private(report, caplog)


async def test_public_only_overrides_environment_credentials_and_redacts_proxy(caplog):
    seen = []
    report = await verify_links(public_only=True, environ={**ENV, "VERIFY_PROXY": f"http://proxy-user:{PROXY_PASSWORD}@proxy.example:8080"},
                                transport=httpx.MockTransport(handler(seen)), now=NOW)
    assert len(seen) == 9 and all(request.method == "GET" for request in seen)
    assert report["proxy"] == {"configured": True, "url": "http://proxy.example:8080"}
    assert all(item["reason"] == "public_only" for item in report["authenticated"])
    assert_private(report, caplog)


async def test_authenticated_chains_are_ordered_single_write_and_no_session_cross_origin(caplog):
    seen = []
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(handler(seen)), now=NOW)
    assert report["mode"] == "with-credentials"
    agent, anyrouter = report["authenticated"]
    assert [step["phase"] for step in agent["steps"]] == ["prepare_waf", "login", "self", "log"]
    assert [step["phase"] for step in anyrouter["steps"]] == ["session", "self", "sign_in", "self", "log"]
    assert agent["session_cookie_received"] and agent["login_checked_in"] is False
    for item in (agent, anyrouter):
        assert item["status"] == "success" and item["session_verified"]
        assert item["action_accepted"] and item["log_confirmed_today"]
        assert item["reward_confirmed"] == 25
    assert [request.url.path for request in seen if request.method == "POST"] == ["/api/user/login", "/api/user/sign_in"]
    assert all(ROLLED not in request.headers.get("Cookie", "") for request in seen if request.url.host != "ps.air-outer.com")
    assert all(IMPORTED not in request.headers.get("Cookie", "") for request in seen if request.url.host != "anyrouter.top")
    assert_private(report, caplog)


@pytest.mark.parametrize("error_kind", ["tls", "timeout"])
async def test_public_network_errors_are_classified_without_exception_or_credentials(error_kind, caplog):
    def failed(request):
        if error_kind == "tls":
            raise httpx.ConnectError("SSL certificate failed " + PASSWORD, request=request)
        raise httpx.ReadTimeout("timeout " + PASSWORD, request=request)
    report = await verify_links(environ={}, transport=httpx.MockTransport(failed), now=NOW)
    assert all(not item["reachable"] for item in report["public"])
    assert {step["error"] for item in report["public"] for step in item["steps"]} == {"tls_error" if error_kind == "tls" else "timeout"}
    assert_private(report, caplog)


async def test_public_waf_detection_never_evaluates_or_replays_html():
    seen = []
    def challenged(request):
        seen.append(request)
        return httpx.Response(200, text=f'<html><script>arg1="abcdef0123456789"; {PASSWORD}</script></html>')
    report = await verify_links(environ={}, transport=httpx.MockTransport(challenged), now=NOW)
    assert len(seen) == 9
    assert all(step["waf_detected"] and not step["waf_solved"] for item in report["public"] for step in item["steps"])
    assert_private(report)


async def test_captcha_page_is_reported_as_waf_and_blocks_authenticated_writes():
    seen = []
    def challenged(request):
        seen.append(request)
        return httpx.Response(200, text='<html><script src="/cdn-cgi/challenge-platform/orchestrate"></script></html>')
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(challenged), now=NOW)
    assert all(request.method == "GET" for request in seen)
    assert all(step["waf_detected"] for item in report["public"] for step in item["steps"])
    assert all(item["status"] == "blocked" for item in report["authenticated"])
    assert_private(report)


async def test_authentication_prepares_waf_only_with_get_before_writes():
    challenge_cache.clear()
    seen = []
    normal = handler(seen)
    def challenged(request):
        if request.url.path == "/" and COOKIE_NAME not in request.headers.get("Cookie", ""):
            seen.append(request)
            return httpx.Response(200, text=f'<script>document.cookie="{COOKIE_NAME}=abcdef0123456789";</script>')
        return normal(request)
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(challenged), now=NOW)
    assert all(item["status"] == "success" and item["steps"][0]["waf_solved"] for item in report["authenticated"])
    assert len([request for request in seen if request.method == "POST"]) == 2
    assert_private(report)
    challenge_cache.clear()


async def test_agent_login_timeout_queries_ledger_without_replaying(caplog):
    seen = []
    env = {key: value for key, value in ENV.items() if key.startswith("VERIFY_AGENTROUTER")}
    report = await verify_links(live=True, environ=env, transport=httpx.MockTransport(handler(seen, timeout_phase="login")), now=NOW)
    assert [r.url.path for r in seen if r.method == "POST"] == ["/api/user/login"]
    assert report["authenticated"][0]["status"] == "already"
    assert_private(report, caplog)


async def test_login_rejection_stops_without_self_or_log_credentials_probe():
    seen = []
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(handler(seen, login_success=False)), now=NOW)
    agent = report["authenticated"][0]
    assert agent["status"] == "manual_required" and not agent["action_accepted"]
    assert [step["phase"] for step in agent["steps"]] == ["prepare_waf", "login"]
    assert_private(report)


async def test_yesterday_logs_cannot_confirm_today_or_infer_reward_from_balance():
    seen = []
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(handler(seen, log_day=NOW - timedelta(days=1), balance_increase=True)), now=NOW)
    for item in report["authenticated"]:
        assert item["status"] == "unverified" and item["log_confirmed_today"] is False
        assert item["reward_confirmed"] is None and item["action_accepted"]
    assert_private(report)


async def test_sign_in_500_html_confirmed_by_today_log_without_replay():
    seen = []
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(handler(seen, sign_status=500)), now=NOW)
    result = report["authenticated"][1]
    assert result["status"] == "already" and not result["action_accepted"] and result["log_confirmed_today"]
    assert len([request for request in seen if request.url.path == "/api/user/sign_in"]) == 1
    assert_private(report)


async def test_sign_in_timeout_queries_log_without_replay(caplog):
    seen = []
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(handler(seen, timeout_phase="sign_in")), now=NOW)
    result = report["authenticated"][1]
    assert result["status"] == "already" and result["write_timeout_unconfirmed"] and result["log_confirmed_today"]
    assert [step["phase"] for step in result["steps"]][-2:] == ["self", "log"]
    assert len([request for request in seen if request.url.path == "/api/user/sign_in"]) == 1
    assert_private(report, caplog)


async def test_untrusted_redirect_never_forwards_credentials_and_url_is_not_echoed():
    seen = []
    def redirect(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.example/?code=private-binding-code"})
    report = await verify_links(live=True, environ=ENV, transport=httpx.MockTransport(redirect), now=NOW)
    assert all(request.url.host != "evil.example" and request.method == "GET" for request in seen)
    assert all(item["status"] == "blocked" for item in report["authenticated"])
    assert_private(report)


async def test_invalid_proxy_is_safe_configuration_error_without_network(caplog):
    seen = []
    report = await verify_links(environ={"VERIFY_PROXY": f"ftp://user:{PROXY_PASSWORD}@proxy.example"},
                                transport=httpx.MockTransport(handler(seen)), now=NOW)
    assert report["error"] == "invalid_proxy_or_timeout" and seen == []
    assert_private(report, caplog)


async def test_partial_credentials_and_malformed_cookie_do_not_mutate():
    seen = []
    report = await verify_links(live=True, environ={"VERIFY_AGENTROUTER_EMAIL": EMAIL, "VERIFY_ANYROUTER_COOKIE": 'session="unterminated'},
                                transport=httpx.MockTransport(handler(seen)), now=NOW)
    assert report["authenticated"][0]["status"] == "skipped"
    assert report["authenticated"][1]["status"] == "blocked"
    assert all(request.method == "GET" for request in seen)
    assert_private(report)


@pytest.mark.parametrize("failure,exit_code", [(False, 0), (True, 1)])
def test_cli_prints_single_json_report_and_meaningful_exit_code(monkeypatch, capsys, failure, exit_code):
    async def offline(**kwargs):
        assert kwargs["public_only"]
        return {"public": [{"reachable": not failure}], "authenticated": []}
    monkeypatch.setattr("scripts.verify_links.verify_links", offline)
    assert main(["--public-only"]) == exit_code
    assert json.loads(capsys.readouterr().out)["public"][0]["reachable"] is not failure
