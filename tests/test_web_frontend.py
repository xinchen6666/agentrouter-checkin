"""Frontend structure and dependency-free JavaScript behavior regressions."""
from __future__ import annotations

import json
import os
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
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
from checkin_app.infra.secrets import SecretBox
from checkin_app.web import WebSettings, create_app
import checkin_app.web as web_package
from checkin_app.web.runtime import WebServices


class Elements(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []
        self.forms: list[dict] = []
        self.current_form: dict | None = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "form":
            self.current_form = {"attrs": attrs, "inputs": []}
            self.forms.append(self.current_form)
        elif tag == "input" and self.current_form is not None:
            self.current_form["inputs"].append(attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self.current_form = None

    def select(self, tag, **attrs):
        return [values for name, values in self.tags
                if name == tag and all(key in values and values[key] == value for key, value in attrs.items())]


@pytest.fixture
def frontend(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "frontend.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "frontend.key")
    provider = AsyncMock(side_effect=AssertionError("Frontend reads must never perform a check-in"))
    accounts = AccountService(factory, box)
    checkins = CheckinService(factory, CheckinRunner(factory, box, run_checkin_fn=provider, site_interval=(0, 0)))
    notifications = NotificationService(factory, box)
    services = WebServices(accounts, checkins, SiteService(factory, box), BotAdminGate(factory), notifications)
    account = accounts.create_account(name="前端测试账号", site_key="agentrouter",
                                      credentials={"auth_type": "access_token", "access_token": "frontend-test-only"})
    settings = WebSettings(_env_file=None, admin_token="frontend-test-admin", background_tasks_enabled=False)
    with TestClient(create_app(settings, services=services)) as client:
        client.headers["X-Admin-Token"] = "frontend-test-admin"
        yield SimpleNamespace(client=client, account=account, accounts=accounts, services=services, provider=provider)
        provider.assert_not_called()
    engine.dispose()


@pytest.mark.parametrize("path", ["/", "/accounts", "/issues", "/reports", "/sites", "/notifications", "/binding", "/accounts/1/history"])
def test_full_pages_keep_strict_csp_and_versioned_local_assets(frontend, path):
    response = frontend.client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "'unsafe-inline'" not in response.headers["content-security-policy"]
    assert "'unsafe-eval'" not in response.headers["content-security-policy"]
    assert "frontend-test-only" not in response.text and "frontend-test-admin" not in response.text
    elements = Elements(response.text)
    sources = [attrs["src"] for attrs in elements.select("script")]
    styles = [attrs["href"] for attrs in elements.select("link", rel="stylesheet")]
    assert len(sources) == 4 and len(styles) == 2
    assert all(url.startswith("/static/") and "?v=" in url for url in sources + styles)
    assert all("src" in attrs for attrs in elements.select("script"))
    assert all("style" not in attrs for _, attrs in elements.tags)
    icon = elements.select("link", rel="icon")
    assert len(icon) == 1 and icon[0]["href"].startswith("/static/favicon.svg?v=")
    assert frontend.client.get(icon[0]["href"]).status_code == 200
    theme_index = next(i for i, (tag, attrs) in enumerate(elements.tags)
                       if tag == "script" and "theme.js" in attrs.get("src", ""))
    css_index = next(i for i, (tag, attrs) in enumerate(elements.tags)
                     if tag == "link" and attrs.get("rel") == "stylesheet")
    assert theme_index < css_index
    assert "defer" not in elements.tags[theme_index][1]


@pytest.mark.parametrize("path", ["/", "/accounts"])
def test_data_tables_declare_scoped_headers_and_hidden_captions(frontend, path):
    elements = Elements(frontend.client.get(path).text)
    headers = elements.select("th")
    assert headers and all(attrs.get("scope") == "col" for attrs in headers)
    captions = elements.select("caption")
    assert len(captions) == len(elements.select("table"))
    assert all("sr-only" in attrs.get("class", "").split() for attrs in captions)


@pytest.mark.parametrize("path,card", [("/sites", "site-card"), ("/binding", "binding-row")])
def test_card_pages_expose_named_sections_without_nested_tables(frontend, path, card):
    """Sites and bindings are card galleries: no table markup, no box-in-box nesting."""
    html = frontend.client.get(path).text
    elements = Elements(html)
    assert not elements.select("table") and not elements.select("caption")
    # Either the card gallery or its empty state must be present, never a table.
    assert card in html or "empty" in html
    # Every card list still names its region for assistive technology.
    assert elements.select("h2")


def test_skip_navigation_and_display_control_are_accessible(frontend):
    elements = Elements(frontend.client.get("/accounts").text)
    assert elements.select("a", href="#main", **{"class": "skip-link"})
    assert elements.select("main", id="main", tabindex="-1")
    assert elements.select("select", **{"data-theme-picker": None, "aria-label": "页面配色"})
    assert elements.select("option", value="system")
    assert elements.select("option", value="light")
    assert elements.select("option", value="dark")
    dialog = elements.select("dialog", id="action-confirmation")
    assert len(dialog) == 1
    assert dialog[0]["aria-labelledby"] == "confirmation-title"
    assert dialog[0]["aria-describedby"] == "confirmation-message"
    assert elements.select("button", **{"data-confirm-cancel": None, "type": "button", "autofocus": None})
    assert elements.select("button", **{"data-confirm-accept": None, "type": "button"})


@pytest.mark.parametrize("path,heading_id", [
    ("/accounts/1/edit", "account-editor-heading"),
    ("/accounts/1/history", "run-history-heading"),
])
def test_user_fragments_provide_programmatic_focus_target(frontend, path, heading_id):
    response = frontend.client.get(path, headers={"HX-Request": "true"})
    assert response.status_code == 200 and "<html" not in response.text
    elements = Elements(response.text)
    assert elements.select("h2", id=heading_id, tabindex="-1", **{"data-fragment-focus": None})


def test_account_forms_preserve_csrf_operation_tokens_and_native_auth_fallback(frontend):
    response = frontend.client.get("/accounts")
    elements = Elements(response.text)
    tokens = []
    for form in elements.forms:
        if form["attrs"].get("method") != "post":
            continue
        csrf = [field for field in form["inputs"] if field.get("name") == "csrf_token"]
        assert len(csrf) == 1 and csrf[0]["value"] == frontend.client.cookies["checkin_csrf"]
        if "data-batch-submit" in form["attrs"]:
            operation = [field for field in form["inputs"] if field.get("name") == "request_id"]
            assert len(operation) == 1 and len(operation[0]["value"]) == 32
            tokens.append(operation[0]["value"])
        if "hx-confirm" in form["attrs"]:
            assert form["attrs"].get("data-confirm-label")
            if "data-selection-action" in form["attrs"]:
                assert form["attrs"]["hx-include"] == "#account-rows tr:not([hidden]) [data-account-pick]:checked"
            elif form["attrs"]["action"] == "/accounts/trigger-all":
                assert "不受勾选或筛选影响" in form["attrs"]["hx-confirm"]
            else:
                assert form["attrs"].get("data-confirm-subject") == "前端测试账号"
    assert len(tokens) == len(set(tokens)) and len(tokens) >= 2
    auth = elements.select("select", name="auth_type")
    assert len(auth) == 1 and "disabled" not in auth[0] and "aria-hidden" not in auth[0]
    assert elements.select("div", **{"class": "auth-tabs", "hidden": None}) or any(
        "auth-tabs" in attrs.get("class", "").split() and "hidden" in attrs
        for attrs in elements.select("div"))
    assert 'class="filter-input"' in response.text and "search-input" not in response.text
    assert "Undefined" not in response.text


def test_offline_javascript_behaviour_suite():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable; CI provisions Node for the offline behavior suite")
    environment = dict(os.environ)
    environment["CHECKIN_STATIC_DIR"] = str(Path(web_package.__file__).resolve().parent / "static")
    script = Path(__file__).parent / "frontend" / "behaviour.test.cjs"
    result = subprocess.run([node, "--test", str(script)], env=environment, capture_output=True,
                            text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_custom_site_fragment_provides_programmatic_focus_target(frontend):
    frontend.services.site_service.upsert_custom_site(
        key="frontend", name="前端测试站点", kind="newapi", base_url="https://frontend.example")
    response = frontend.client.get("/sites/frontend/edit", headers={"HX-Request": "true"})
    assert response.status_code == 200 and "<html" not in response.text
    assert Elements(response.text).select("h2", id="site-editor-heading", tabindex="-1",
                                         **{"data-fragment-focus": None})


@pytest.mark.skipif(not os.environ.get("CHECKIN_PLAYWRIGHT_MODULE"),
                    reason="Opt-in browser smoke: set CHECKIN_PLAYWRIGHT_MODULE to an external Playwright installation")
def test_frontend_browser_smoke(frontend, tmp_path):
    """Render real SSR fixtures; all browser writes are intercepted, never executed."""
    node = shutil.which("node")
    assert node is not None, "The opt-in browser smoke needs Node.js"
    frontend.services.site_service.upsert_custom_site(
        key="frontend", name="前端测试站点", kind="newapi", base_url="https://frontend.example")
    from datetime import UTC, datetime, timedelta
    from checkin_app.infra.models import RunLogModel

    now = datetime(2026, 12, 12, 4, tzinfo=UTC)
    # The site cards render real templates, but only synthetic local observations.
    live_site = dict(status='ok', http_status=200, latency_ms=143, checked_at=now,
                     last_success_at=now, quota_mismatch=False, stale=False, consecutive_failures=0)
    site_results = {'agentrouter': live_site, 'anyrouter': dict(live_site, status='upstream_error',
                    http_status=503, latency_ms=629, consecutive_failures=2, last_success_at=now - timedelta(hours=2))}
    frontend.services.site_health = SimpleNamespace(list_results=lambda: site_results,
                                                     check=AsyncMock(return_value=dict(live_site, latency_ms=82)))
    frontend.accounts.clock = frontend.services.checkin_service.clock = lambda: now
    with frontend.accounts.session_factory() as session:
        for days in range(30):
            if days in {2, 10}:
                continue
            reward = None if days in {3, 18} else (days * 7 + 11) % 19
            session.add(RunLogModel(account_id=frontend.account["id"], site_key="agentrouter", status="success",
                                    started_at=now - timedelta(days=days), reward=reward or 0,
                                    evidence={"reward_confirmed": reward}))
        session.commit()
    paths = ["/", "/accounts", "/accounts?today=success", "/accounts?today=not_run&site_key=agentrouter",
             "/sites", "/notifications", "/binding", "/accounts/1/edit",
             "/accounts/1/history", "/sites/frontend/edit"]
    fixtures = {}
    for group, headers in (("pages", {}), ("fragments", {"HX-Request": "true"})):
        fixtures[group] = {}
        for path in paths:
            response = frontend.client.get(path, headers=headers)
            assert response.status_code == 200, path
            fixtures[group][path] = {"status": response.status_code, "headers": dict(response.headers),
                                     "body": response.text}
    checked = frontend.client.post('/sites/agentrouter/health', headers={
        'HX-Request': 'true', 'X-CSRF-Token': frontend.client.cookies['checkin_csrf']})
    assert checked.status_code == 200
    fixtures['checked'] = checked.text
    frontend.accounts.update_account(1, group_name='日常', tags='VIP, 主力')
    for name, enabled in (("备用账号", False), ("工作账号", True)):
        frontend.accounts.create_account(name=name, enabled=enabled, site_key="agentrouter",
                                         group_name='日常' if enabled else '', tags='vip, 月付' if enabled else '',
                                         credentials={"auth_type": "access_token", "access_token": "local-smoke-account"})
    for group, headers in (("pages", {}), ("fragments", {"HX-Request": "true"})):
        path = "/accounts?site_key=agentrouter"
        response = frontend.client.get(path, headers=headers)
        assert response.status_code == 200
        fixtures[group][path] = {"status": 200, "headers": dict(response.headers), "body": response.text}
    frontend.accounts.organize_selected([frontend.accounts.get_account(3)['selection_token']],
                                        action='move', value='项目 A')
    organized = frontend.client.get('/accounts?site_key=agentrouter', headers={'HX-Request': 'true'})
    assert organized.status_code == 200
    fixtures['organized'] = organized.text
    # Render the task center separately: do not perturb the existing account
    # page fixtures with an active receipt or a polling placeholder.
    from checkin_app.infra.batches import BatchItemModel, BatchRunModel
    live = '5a7e240c' + '0' * 24
    with frontend.accounts.session_factory() as session:
        for i, state in enumerate(('running', 'completed', 'interrupted', 'completed')):
            job_id = live if i == 0 else f'{i * 123456789:08x}' + '1' * 24
            created = now - timedelta(hours=i + 1)
            session.add(BatchRunModel(id=job_id, request_key=f'smoke-key-{i}', status=state,
                                      trigger='bot' if i in (1, 2) else 'manual', created_at=created,
                                      finished_at=None if not i else created + timedelta(seconds=31),
                                      scope={'site_key': 'agentrouter'} if i == 1 else {}))
            session.flush()
            for j, outcome in enumerate(('already', 'success', 'unverified', 'failed', state if state != 'completed' else 'success')):
                done = outcome not in ('running', 'interrupted')
                reward = 5 if outcome == 'success' else 0
                session.add(BatchItemModel(batch_id=job_id, account_id=j + 1, site_key='agentrouter',
                                           status='completed' if done else outcome, started_at=created,
                                           finished_at=created + timedelta(seconds=6 * j) if done else None,
                                           result={'status': outcome, 'reward': reward,
                                                   'reward_known': outcome in ('success', 'already')} if done else None))
        session.commit()
    for url in ('/batches', '/batches?status=completed&trigger=bot', f'/batches/{live}/detail'):
        for group, headers in (('pages', {}), ('fragments', {'HX-Request': 'true'})):
            response = frontend.client.get(url, headers=headers)
            assert response.status_code == 200, url
            fixtures[group][url] = {'status': 200, 'headers': dict(response.headers), 'body': response.text}
    # Isolate synthetic issue rows from the earlier account and batch fixtures.
    from checkin_app.infra.models import AccountModel
    for name, site, hours, group in [('项目主账号', 'anyrouter', -5, '日常'), ('运营账号', 'frontend', None, '协作'),
                                     ('备用账号', 'anyrouter', 36, '日常'), ('工作会话', 'frontend', 72, '协作')]:
        frontend.accounts.create_account(name=name, site_key=site, group_name=group,
            credentials={'auth_type': 'session', 'cookies': {'session': 'offline-only'},
                         'cookie_attributes': {'session': {'expires': (now + timedelta(hours=hours)).timestamp()}
                                               if hours else {}}})
    with frontend.accounts.session_factory() as session:
        held = session.get(AccountModel, 4)
        held.manual_hold, held.consecutive_failures, held.last_status = True, 3, 'failed'
        held.last_run_at = now - timedelta(hours=1)
        review = session.get(AccountModel, 5)
        review.last_status, review.last_run_at = 'unverified', now - timedelta(minutes=10)
        session.commit()
    for url in ('/issues', '/issues?kind=expiring&site_key=', '/issues?kind=expiring&site_key=anyrouter',
                '/issues?kind=unknown&site_key=anyrouter', '/accounts/6/edit'):
        response = frontend.client.get(url)
        assert response.status_code == 200, url
        assert 'offline-only' not in response.text
        fixtures['pages'][url] = {'status': 200, 'headers': dict(response.headers), 'body': response.text}
    # Synthetic business days for comparing months, mixed-result days, and a
    # site-scoped download. Never mutate the earlier browser fixtures.
    with frontend.accounts.session_factory() as session:
        for identifier, site in [(2, 'agentrouter'), (3, 'agentrouter'), (4, 'anyrouter'), (5, 'frontend'), (6, 'anyrouter')]:
            for ago in range(18):
                when = now - timedelta(days=ago)
                if ago in {2, 10} and identifier != 6:
                    continue
                status = ('failed' if ago == 2 or (identifier + ago) % 9 == 0 else
                          'unverified' if (identifier + ago) % 11 == 0 else 'success')
                reward = round(0.75 * ((ago + 3) * identifier % 16), 2) if status == 'success' else None
                session.add(RunLogModel(account_id=identifier, site_key=site, status=status, started_at=when,
                                        business_date=when.date().isoformat(), reward=reward or 0,
                                        evidence={'reward_confirmed': reward}))
        session.commit()
    for url in ('/reports', '/reports?month=2026-11&site_key=&dimension=account&order=reward',
                '/reports?month=2026-12&site_key=agentrouter&dimension=account&order=reward',
                '/reports?month=2026-12&site_key=agentrouter&dimension=group&order=reliability',
                '/reports/export.csv?start=2026-12-01&end=2026-12-12&site_key=agentrouter'):
        response = frontend.client.get(url)
        assert response.status_code == 200, url
        assert 'offline-only' not in response.text
        fixtures['pages'][url] = {'status': 200, 'headers': dict(response.headers), 'body': response.text}
    fixture_file = tmp_path / "browser-fixtures.json"
    fixture_file.write_text(json.dumps(fixtures, ensure_ascii=False), encoding="utf-8")
    screenshots = Path(os.environ.get("CHECKIN_BROWSER_OUTPUT_DIR", str(tmp_path / "screenshots")))
    screenshots.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment["CHECKIN_STATIC_DIR"] = str(Path(web_package.__file__).resolve().parent / "static")
    script = Path(__file__).parent / "frontend" / "browser-smoke.cjs"
    result = subprocess.run([node, str(script), str(fixture_file), str(screenshots)], env=environment,
                             capture_output=True, text=True, timeout=180, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["checks"] >= 37
    print(result.stdout)
