"""Suite-wide isolation from ambient configuration.

``WebSettings`` reads real environment variables, so a developer shell or CI job
that exports ``PUBLIC_BASE_URL`` / ``ENABLE_BACKGROUND_TASKS`` would otherwise
change cookie security flags and background-service startup inside tests. Each
test starts from a clean configuration environment; a test that needs a variable
still sets it with ``monkeypatch`` inside its own body.
"""
from __future__ import annotations

import pytest

CONFIGURATION_VARIABLES = (
    "ADMIN_TOKEN",
    "DB_URL",
    "CHECKIN_DATABASE_URL",
    "SECRET_KEY_PATH",
    "INSTANCE_LOCK_PATH",
    "PUBLIC_BASE_URL",
    "ENABLE_BACKGROUND_TASKS",
    "SITES_JSON",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_CHAT_ID",
    "FEISHU_OPEN_ID",
    "FEISHU_WEBHOOK_URL",
    "FEISHU_WEBHOOK_SECRET",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TELEGRAM_PROXY_URL",
    "NOTIFY_STRATEGY",
    "VERIFY_PROXY",
    "VERIFY_AGENTROUTER_EMAIL",
    "VERIFY_AGENTROUTER_PASSWORD",
    "VERIFY_ANYROUTER_COOKIE",
)


@pytest.fixture(autouse=True)
def isolated_configuration_environment(monkeypatch):
    """Remove deployment configuration so only the test's own values apply."""
    for name in CONFIGURATION_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    yield