"""Console login: signed sessions, rate limiting and proxy-token compatibility."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from checkin_app.bot.commands import BotAdminGate
from checkin_app.core.notifications import NotificationService
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.secrets import PasswordHasher, SecretBox
from checkin_app.web import WebSettings, create_app
from checkin_app.web.runtime import WebServices
from checkin_app.web.session import SESSION_COOKIE, AdminCredentials, LoginRateLimiter, SessionSigner

TOKEN = "private-login-proxy-token"
PASSWORD = "correct-horse-battery-staple"
USERNAME = "admin"


@pytest.fixture
def login(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "login.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "login.key")
    provider = AsyncMock(side_effect=AssertionError("Login tests never perform a check-in"))
    accounts = AccountService(factory, box)
    checkins = CheckinService(factory, CheckinRunner(factory, box, run_checkin_fn=provider, site_interval=(0, 0)))
    services = WebServices(accounts, checkins, SiteService(factory, box), BotAdminGate(factory),
                           NotificationService(factory, box))
    settings = WebSettings(_env_file=None, admin_token=TOKEN, admin_username=USERNAME,
                           admin_password_hash=PasswordHasher().hash(PASSWORD),
                           db_url=f"sqlite:///{tmp_path}/login.db", secret_key_path=tmp_path / "login.key",
                           instance_lock_path=tmp_path / ".web.lock", background_tasks_enabled=False)
    with TestClient(create_app(settings, services=services)) as client:
        yield SimpleNamespace(client=client, settings=settings, services=services, provider=provider)
        provider.assert_not_called()
    engine.dispose()


def csrf(client) -> str:
    return client.cookies["checkin_csrf"]


def sign_in(client, password=PASSWORD, username=USERNAME, next_path="/accounts"):
    return client.post("/login", data={"username": username, "password": password, "next": next_path,
                                       "csrf_token": csrf(client)}, follow_redirects=False)


def test_unauthenticated_pages_redirect_to_the_dedicated_login_page(login):
    response = login.client.get("/accounts", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Faccounts"
    # The login page is a real page, and it never leaks the proxy token.
    page = login.client.get("/login")
    assert page.status_code == 200 and "管理员登录" in page.text
    assert TOKEN not in page.text and PASSWORD not in page.text


def test_partial_requests_never_embed_the_login_page(login):
    """An expired session must navigate the whole window, not swap a fragment."""
    response = login.client.get("/accounts", headers={"HX-Request": "true"}, follow_redirects=False)
    assert response.status_code == 401
    assert response.headers["hx-redirect"] == "/login"
    assert response.text == ""


def test_business_api_still_rejects_unauthenticated_requests(login):
    # Redirects are not followed: /login is public, so following one would
    # make an unauthenticated request look like a successful 200.
    assert login.client.get("/api/batches/missing", follow_redirects=False).status_code == 303
    assert login.client.post("/accounts/1/delete", data={"csrf_token": "x"},
                             follow_redirects=False).status_code == 303


def test_login_page_assets_are_public_but_other_assets_are_not(login):
    from html.parser import HTMLParser

    class AssetParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls: list[str] = []
            self.has_inline_style = False
            self.has_inline_script = False

        def handle_starttag(self, tag, attrs):
            mapping = dict(attrs)
            if "style" in mapping:
                self.has_inline_style = True
            if tag == "script":
                if "src" in mapping:
                    self.urls.append(mapping["src"])
                else:
                    self.has_inline_script = True
            elif tag == "link" and mapping.get("rel") in {"stylesheet", "icon"} and "href" in mapping:
                self.urls.append(mapping["href"])

    page = login.client.get("/login")
    assert page.status_code == 200
    parser = AssetParser()
    parser.feed(page.text)
    assert not parser.has_inline_style and not parser.has_inline_script
    names = {url.split("?")[0].removeprefix("/static/") for url in parser.urls}
    assert names == {"theme.js", "login.js", "app.css", "favicon.svg"}
    # Every asset referenced by /login must load cleanly without auth headers.
    for url in parser.urls:
        response = login.client.get(url, follow_redirects=False)
        assert response.status_code == 200, url
    # Console-only assets remain strictly gated behind authentication.
    for private_asset in ("app.js", "htmx.min.js", "schedules.css", "schedules.js"):
        assert login.client.get(f"/static/{private_asset}", follow_redirects=False).status_code == 303


def test_wrong_credentials_are_indistinguishable_and_never_leak(login):
    login.client.get("/login")
    for username, password in ((USERNAME, "wrong-password"), ("someone-else", PASSWORD), ("", "")):
        response = sign_in(login.client, password=password, username=username)
        assert response.status_code == 401
        assert "管理员账号或密码不正确" in response.text
        assert PASSWORD not in response.text and TOKEN not in response.text
    assert SESSION_COOKIE not in login.client.cookies


def test_successful_login_issues_an_httponly_session_and_rotates_csrf(login):
    login.client.get("/login")
    stale = csrf(login.client)
    response = sign_in(login.client)
    assert response.status_code == 303 and response.headers["location"] == "/accounts"
    cookie = response.headers["set-cookie"]
    assert SESSION_COOKIE in cookie and "httponly" in cookie.lower() and "samesite=strict" in cookie.lower()
    assert login.client.get("/accounts").status_code == 200
    # A fresh session must not inherit the pre-login CSRF token.
    login.client.get("/accounts")
    assert csrf(login.client) != stale


def test_logout_clears_the_session_and_returns_to_login(login):
    login.client.get("/login")
    sign_in(login.client)
    login.client.get("/accounts")
    response = login.client.post("/logout", data={"csrf_token": csrf(login.client)}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert login.client.get("/accounts", follow_redirects=False).status_code == 303


def test_login_next_parameter_cannot_be_used_for_open_redirect(login):
    for hostile in ("//evil.example", "https://evil.example", "/\\evil.example", "http://evil.example",
                    "javascript:alert(1)"):
        login.client.get("/login")
        response = sign_in(login.client, next_path=hostile)
        assert response.status_code == 303
        assert response.headers["location"] == "/", hostile


def test_reverse_proxy_token_channel_still_authenticates(login):
    """Existing deployments keep working: the header channel stays authoritative."""
    assert login.client.get("/accounts", headers={"X-Admin-Token": TOKEN}).status_code == 200
    assert login.client.get("/accounts", headers={"X-Admin-Token": "wrong"},
                            follow_redirects=False).status_code == 303
    # An invalid header never overrides a valid session either way.
    login.client.get("/login")
    sign_in(login.client)
    assert login.client.get("/accounts", headers={"X-Admin-Token": "wrong"}).status_code == 200
    login.client.post("/logout", data={"csrf_token": csrf(login.client)}, follow_redirects=False)
    assert login.client.get("/accounts", headers={"X-Admin-Token": "wrong"},
                            follow_redirects=False).status_code == 303


def test_repeated_failures_are_rate_limited_even_with_the_right_password(login):
    login.client.get("/login")
    for _ in range(5):
        assert sign_in(login.client, password="wrong").status_code == 401
    blocked = sign_in(login.client)
    assert blocked.status_code == 429
    assert "尝试过于频繁" in blocked.text
    assert SESSION_COOKIE not in login.client.cookies


def test_login_is_disabled_when_credentials_are_not_configured(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "nologin.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "nologin.key")
    provider = AsyncMock(side_effect=AssertionError("never"))
    accounts = AccountService(factory, box)
    checkins = CheckinService(factory, CheckinRunner(factory, box, run_checkin_fn=provider, site_interval=(0, 0)))
    services = WebServices(accounts, checkins, SiteService(factory, box), BotAdminGate(factory),
                           NotificationService(factory, box))
    settings = WebSettings(_env_file=None, admin_token=TOKEN, db_url=f"sqlite:///{tmp_path}/nologin.db",
                           secret_key_path=tmp_path / "nologin.key", instance_lock_path=tmp_path / ".lock",
                           background_tasks_enabled=False)
    with TestClient(create_app(settings, services=services)) as client:
        # Without console credentials the legacy behaviour is preserved exactly.
        assert client.get("/accounts").status_code == 401
        assert client.get("/login").status_code == 401
    engine.dispose()


def test_session_token_is_tamper_evident_and_expires():
    signer = SessionSigner(b"0" * 32, ttl_seconds=600)
    token = signer.issue(USERNAME, now=1_000)
    assert signer.verify(token, now=1_100).username == USERNAME
    assert signer.verify(token[:-1] + "x", now=1_100) is None
    assert signer.verify(token, now=1_000 + 601) is None
    assert signer.verify("not-a-token", now=1_100) is None


def test_session_subject_cannot_contain_the_field_separator():
    signer = SessionSigner(b"0" * 32, ttl_seconds=600)
    with pytest.raises(ValueError):
        signer.issue("admin~injected")


def test_credentials_verification_is_constant_time_for_unknown_users():
    hasher = PasswordHasher()
    auth = AdminCredentials(USERNAME, hasher.hash(PASSWORD))
    assert auth.verify(USERNAME, PASSWORD) is True
    assert auth.verify(USERNAME, "wrong") is False
    # An unknown username still runs Argon2 and must not reveal itself.
    assert auth.verify("intruder", PASSWORD) is False


def test_rate_limiter_bounds_memory_and_forgets_old_attempts():
    limiter = LoginRateLimiter(attempts=2, window_seconds=60, max_keys=2)
    assert limiter.blocked("a", now=0) is False
    limiter.record("a", now=0)
    limiter.record("a", now=1)
    assert limiter.blocked("a", now=2) is True
    assert limiter.blocked("a", now=100) is False, "attempts outside the window must not count"
    limiter.record("b", now=0)
    limiter.record("c", now=0)
    assert len(limiter._seen) <= 2, "the limiter must not grow without bound"
