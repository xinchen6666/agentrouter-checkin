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


@pytest.mark.parametrize("path", ["/", "/accounts", "/sites", "/notifications", "/binding", "/accounts/1/history"])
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
    paths = ["/", "/accounts", "/sites", "/notifications", "/binding", "/accounts/1/edit",
             "/accounts/1/history", "/sites/frontend/edit"]
    fixtures = {}
    for group, headers in (("pages", {}), ("fragments", {"HX-Request": "true"})):
        fixtures[group] = {}
        for path in paths:
            response = frontend.client.get(path, headers=headers)
            assert response.status_code == 200, path
            fixtures[group][path] = {"status": response.status_code, "headers": dict(response.headers),
                                     "body": response.text}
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
