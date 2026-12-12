"""只读体检（doctor）回归：分类、退出码、密钥配对与脱敏边界。"""

from __future__ import annotations

import json

import httpx
import pytest
from sqlmodel import Session

from checkin_app.cli import main
from checkin_app.diagnostics import run_doctor
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.web.settings import WebSettings

STATUS_OK = {"success": True, "data": {"system_name": "AgentRouter", "quota_per_unit": 500_000}}


def make_env(tmp_path, *, quota_per_unit=500_000, password="private-passphrase"):
    """初始化带一个加密账号的数据库，返回 (settings, db_path, key_path, secret_cipher)。"""
    db_path = tmp_path / "checkin.db"
    key_path = tmp_path / "credential.key"
    engine = init_db(create_db_engine(db_path))
    box = SecretBox(key_path)
    cipher = box.encrypt({"auth_type": "session", "password": password, "cookies": {"session": password}})
    with Session(engine) as session:
        session.add(AccountModel(name="primary", site_key="agentrouter", secret_cipher=cipher))
        session.commit()
    engine.dispose()
    settings = WebSettings(
        _env_file=None,
        DB_URL=f"sqlite:///{db_path}",
        SECRET_KEY_PATH=str(key_path),
        ADMIN_TOKEN="x" * 40,
        PUBLIC_BASE_URL="https://checkin.example.com",
    )
    return settings, db_path, key_path, cipher


def transport(body=None, status=200):
    text = json.dumps(STATUS_OK) if body is None else body if isinstance(body, str) else json.dumps(body)
    return httpx.MockTransport(lambda request: httpx.Response(status, text=text))


def failing_transport(error):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return httpx.MockTransport(handler)


async def test_doctor_healthy_site_reports_ok(tmp_path):
    settings, *_ = make_env(tmp_path)
    report = await run_doctor(settings, only_sites=("agentrouter",), transport=transport())
    assert report.result == "ok"
    assert report.exit_code == 0
    assert {check.id for check in report.checks} >= {"settings", "admin_token", "public_base_url", "database", "vault", "sites_source"}
    assert len(report.sites) == 1
    site = report.sites[0]
    assert site.status == "ok"
    assert site.http_status == 200
    assert site.domain_used == "https://ps.air-outer.com"
    assert site.quota_unit_differs is False
    payload = report.as_dict()
    assert payload["schema_version"] == 1 and payload["result"] == "ok"
    assert payload["sites"][0]["quota_per_unit"] == 500_000


@pytest.mark.parametrize('marker', [999, 'malformed-private-marker', None])
async def test_newer_or_invalid_schema_cannot_be_downgraded(tmp_path, marker):
    from checkin_app.infra.migrations import MigrationError

    settings, path, _, cipher = make_env(tmp_path)
    engine = create_db_engine(path)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("UPDATE app_settings SET value=? WHERE key='schema_version'", (marker,))
        report = await run_doctor(settings, skip_network=True)
        assert report.exit_code == 2 and '不要降级' in str(report.as_dict())
        assert 'malformed-private-marker' not in str(report.as_dict())
        with pytest.raises(MigrationError, match='Unsupported database schema'):
            init_db(engine)
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT value FROM app_settings WHERE key='schema_version'").one()[0] == marker
            assert connection.exec_driver_sql('SELECT secret_cipher FROM accounts').scalar_one() == cipher
    finally:
        engine.dispose()


async def test_doctor_flags_quota_unit_drift(tmp_path):
    settings, *_ = make_env(tmp_path)
    report = await run_doctor(
        settings,
        only_sites=("agentrouter",),
        transport=transport({"success": True, "data": {"quota_per_unit": 1_000_000}}),
    )
    assert report.result == "warn" and report.exit_code == 1
    site = report.sites[0]
    assert site.quota_unit_differs is True
    assert any("quota_per_unit" in hint for hint in report.hints)


async def test_doctor_classifies_waf_challenge_as_warning(tmp_path):
    settings, *_ = make_env(tmp_path)
    challenge = '<html><script>var arg1="a"</script><noscript>acw_sc__v2</noscript></html>'
    report = await run_doctor(settings, only_sites=("agentrouter",), transport=transport(body=challenge))
    assert report.sites[0].status == "waf_challenge"
    assert report.result == "warn" and report.exit_code == 1


async def test_doctor_classifies_forbidden_separately_from_network(tmp_path):
    settings, *_ = make_env(tmp_path)
    report = await run_doctor(settings, only_sites=("agentrouter",), transport=transport(body="forbidden", status=403))
    assert report.sites[0].status == "forbidden"
    assert report.result == "warn"
    assert any("403" in hint for hint in report.hints)


async def test_doctor_network_failure_is_failure(tmp_path):
    settings, *_ = make_env(tmp_path)
    report = await run_doctor(
        settings, only_sites=("agentrouter",), transport=failing_transport(httpx.ConnectError("offline"))
    )
    assert report.sites[0].status == "network"
    assert report.result == "fail" and report.exit_code == 2


async def test_doctor_detects_key_database_mismatch(tmp_path):
    settings, _, key_path, _ = make_env(tmp_path)
    unrelated = SecretBox(tmp_path / "other.key")
    unrelated.encrypt({"auth_type": "session"})
    # 用另一把 0600 密钥替换路径，模拟"恢复错备份"。
    key_path.write_bytes((tmp_path / "other.key").read_bytes())
    settings = settings.model_copy(update={"secret_key_path": key_path})
    report = await run_doctor(settings, skip_network=True)
    vault = next(check for check in report.checks if check.id == "vault")
    assert vault.level == "fail"
    assert "不匹配" in vault.detail
    assert report.result == "fail" and report.exit_code == 2


async def test_doctor_missing_database_only_warns(tmp_path):
    settings = WebSettings(
        _env_file=None,
        DB_URL=f"sqlite:///{tmp_path / 'absent.db'}",
        SECRET_KEY_PATH=str(tmp_path / "absent.key"),
    )
    report = await run_doctor(settings, skip_network=True)
    assert report.result == "warn" and report.exit_code == 1
    assert next(check for check in report.checks if check.id == "database").level == "warn"


async def test_doctor_never_echoes_credentials_or_key_material(tmp_path):
    settings, _, key_path, _ = make_env(tmp_path, password="super-secret-passphrase")
    report = await run_doctor(settings, skip_network=True)
    payload = json.dumps(report.as_dict(), ensure_ascii=False)
    text = report.as_text()
    key_material = key_path.read_text().strip()
    for rendered in (payload, text):
        assert "super-secret-passphrase" not in rendered
        assert key_material not in rendered
    assert "x" * 40 not in payload


def test_cli_doctor_json_and_exit_code(tmp_path, monkeypatch, capsys):
    settings, db_path, key_path, _ = make_env(tmp_path)
    monkeypatch.setenv("DB_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("SECRET_KEY_PATH", str(key_path))
    monkeypatch.setenv("ADMIN_TOKEN", "x" * 40)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://checkin.example.com")
    code = main(["doctor", "--json", "--skip-network"])
    out = capsys.readouterr().out.strip()
    assert code == 0
    assert "\n" not in out  # 单行 JSON，方便采集
    payload = json.loads(out)
    assert payload["result"] == "ok" and payload["exit_code"] == 0
    assert payload["checks"]


def test_cli_version(capsys):
    assert main(["version"]) == 0
    assert "agentrouter-checkin" in capsys.readouterr().out


def test_cli_requires_a_command(capsys):
    assert main([]) == 2
    assert "usage" in capsys.readouterr().out.lower()


async def test_doctor_corrupt_database_is_failure(tmp_path):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"this is definitely not a sqlite database")
    settings = WebSettings(
        _env_file=None,
        DB_URL=f"sqlite:///{broken}",
        SECRET_KEY_PATH=str(tmp_path / "missing.key"),
    )
    report = await run_doctor(settings, skip_network=True)
    database = next(check for check in report.checks if check.id == "database")
    assert database.level == "fail"
    assert report.result == "fail" and report.exit_code == 2
