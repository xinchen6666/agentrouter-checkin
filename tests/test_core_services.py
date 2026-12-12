"""D-01/D-03/D-05/D-07/D-12: encrypted facades and parallel site batches."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, select

from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, CredentialBundle, VerificationEvidence


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "services.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "services.key")
    clock = lambda: datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
    accounts = AccountService(factory, box, clock=clock)
    yield factory, box, clock, accounts
    engine.dispose()


def create(accounts, **fields):
    return accounts.create_account(name="demo", site_key="agentrouter", credentials={"auth_type": "password", "username": "mail@example.test", "password": "private-passphrase"}, jitter_seconds=0, **fields)


def test_account_crud_partial_update_and_credential_encryption_roundtrip(env):
    factory, box, _, accounts = env
    view = create(accounts)
    assert view["id"] and view["site_id"] and view["next_run_at"]
    assert view["auth_type"] == "password"
    with factory() as session:
        account = session.get(AccountModel, view["id"])
        assert b"private-passphrase" not in account.secret_cipher
        assert box.decrypt(account.secret_cipher)["password"] == "private-passphrase"
        original_cipher = account.secret_cipher
    updated = accounts.update_account(view["id"], {"name": "renamed"})
    assert updated["name"] == "renamed" and updated["cron_expr"] == "0 1 * * *"
    with factory() as session:
        assert session.get(AccountModel, view["id"]).secret_cipher == original_cipher
    serialized = json.dumps(accounts.list_accounts(), default=str)
    assert "private-passphrase" not in serialized and "secret_cipher" not in serialized
    accounts.set_credentials(view["id"], CredentialBundle("session", cookies={"session": "new-private"}, cookie_attributes={"session": {"domain": "ps.air-outer.com", "path": "/", "secure": True}}))
    with factory() as session:
        payload = box.decrypt(session.get(AccountModel, view["id"]).secret_cipher)
        assert payload["cookies"] == {"session": "new-private"}
        assert payload["cookie_attributes"]["session"]["secure"] is True
        assert "password" not in payload or payload["password"] is None
    assert accounts.pause(view["id"])["enabled"] is False
    assert accounts.resume(view["id"])["enabled"] is True
    accounts.delete_account(view["id"])
    assert accounts.list_accounts() == []
    with pytest.raises(LookupError):
        accounts.get_account(view["id"])


def test_clear_hold_is_explicit_and_resets_failures(env):
    factory, _, _, accounts = env
    identifier = create(accounts)["id"]
    with factory() as session:
        account = session.get(AccountModel, identifier)
        account.manual_hold = True
        account.consecutive_failures = 3
        session.add(account)
        session.commit()
    assert accounts.resume(identifier)["manual_hold"]
    accounts.set_credentials(identifier, {"auth_type": "session", "cookies": {"session": "replacement"}, "session": {"verified": True}})
    assert accounts.get_account(identifier)["manual_hold"]
    cleared = accounts.clear_manual_hold(identifier)
    assert not cleared["manual_hold"] and cleared["consecutive_failures"] == 0
    with factory() as session:
        account = session.get(AccountModel, identifier)
        assert "session" not in env[1].decrypt(account.secret_cipher)


def test_account_edits_preserve_public_latest_run(env):
    factory, _, clock, accounts = env
    identifier = create(accounts)["id"]
    with factory() as session:
        session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="success",
                                message="confirmed", finished_at=clock(), traces=[{"note": "not a summary"}]))
        session.commit()
    expected = accounts.get_account(identifier)["latest_run"]
    assert expected["message"] == "confirmed" and not expected["traces"]
    assert accounts.pause(identifier)["latest_run"] == expected
    assert accounts.resume(identifier)["latest_run"] == expected
    assert accounts.update_account(identifier, name="renamed")["latest_run"] == expected
    assert accounts.clear_manual_hold(identifier)["latest_run"] == expected


def test_timezone_change_recalculates_only_linked_schedules(env):
    factory, box, clock, accounts = env
    sites = SiteService(factory, box, clock=clock)
    site = sites.upsert_custom_site(key="zone", name="Zone", kind="newapi",
                                    base_url="https://zone.example", timezone="Asia/Shanghai")
    other = create(accounts)
    initial = clock() + timedelta(minutes=15)
    with factory() as session:
        for name, site_id in (("linked", site["id"]), ("legacy", None)):
            session.add(AccountModel(name=name, site_key="zone", site_id=site_id, secret_cipher=b"unused",
                                     next_run_at=initial, cron_expr="0 1 * * *", jitter_seconds=0,
                                     enabled=site_id is not None, manual_hold=site_id is None,
                                     last_success_date="2026-11-28"))
        session.commit()
    sites.upsert_custom_site(key="zone", name="Renamed", timezone="Asia/Shanghai")
    assert all(a["next_run_at"] == initial for a in accounts.list_accounts("zone"))
    sites.upsert_custom_site(key="zone", timezone="UTC")
    linked, legacy = accounts.list_accounts("zone")
    for account in (linked, legacy):
        assert account["next_run_at"] == datetime(2026, 11, 30, 1, tzinfo=UTC)
        assert account["last_success_date"] == "2026-11-28"
    assert not legacy["enabled"] and legacy["manual_hold"]
    assert accounts.get_account(other["id"])["next_run_at"] == other["next_run_at"]


def test_site_id_link_and_change_require_new_credentials(env):
    _, _, _, accounts = env
    sites = SiteService(env[0], env[1])
    builtin = sites.list_sites()
    agent = next(site for site in builtin if site["key"] == "agentrouter")
    account = accounts.create_account(name="id-only", site_id=agent["id"], credentials={"auth_type": "session", "cookies": {}})
    assert account["site_key"] == "agentrouter"
    with pytest.raises(ValueError, match="New site credentials"):
        accounts.update_account(account["id"], site_key="anyrouter")
    updated = accounts.update_account(account["id"], site_key="anyrouter", credentials={"auth_type": "session", "cookies": {"session": "different-site"}})
    assert updated["site_key"] == "anyrouter"
    assert len(accounts.list_accounts("anyrouter")) == 1
    assert accounts.list_accounts("agentrouter") == []


@pytest.mark.parametrize("fields", [{"cron_expr": "invalid"}, {"cron_expr": "* * * * * *"}, {"jitter_seconds": -1}, {"name": " "}, {"enabled": "yes"}, {"claim_token": "bad"}])
def test_invalid_partial_fields_rejected_without_mutation(env, fields):
    account = create(env[3])
    with pytest.raises(ValueError):
        env[3].update_account(account["id"], fields)
    assert env[3].get_account(account["id"])["name"] == "demo"


async def test_run_history_latest_summary_stats_and_cascade_delete(env):
    factory, box, clock, accounts = env
    identifier = create(accounts)["id"]
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "confirmed", balance_delta=100, verification=VerificationEvidence(reward_confirmed=25)))
    runner = CheckinRunner(factory, box, run_checkin_fn=provider, clock=clock, site_interval=(0, 0))
    service = CheckinService(factory, runner, clock=clock)
    assert (await service.trigger_checkin(identifier, "bot")).status.is_ok
    # D-05: duplicate same-day confirmation and balance deltas do not inflate reward.
    provider.return_value = CheckinOutcome(CheckinStatus.ALREADY, "already", balance_delta=300, verification=VerificationEvidence(reward_confirmed=25))
    await service.trigger_checkin(identifier)
    history = service.get_run_history(identifier, 1)
    assert len(history) == 1 and history[0]["status"] == "already"
    assert accounts.list_accounts()[0]["latest_run"]["id"] == history[0]["id"]
    stats = service.get_stats()
    assert stats["success"] == 1
    assert stats["run_count"] == 2 and stats["run_counts"]["already"] == 1
    assert stats["total_reward"] == 25
    assert stats["sites"]["agentrouter"]["date"] == "2026-11-29"
    accounts.delete_account(identifier)
    with factory() as session:
        assert session.exec(select(RunLogModel)).all() == []
        assert session.exec(select(NotificationOutboxModel)).all() == []


async def test_trigger_all_runs_one_at_a_time_and_filters_held_paused_site(env):
    factory, _, clock, accounts = env
    first = create(accounts)["id"]
    second = create(accounts)["id"]
    paused = create(accounts)["id"]
    accounts.pause(paused)
    accounts.create_account(name="other-site", site_key="anyrouter", credentials={"auth_type": "session"})
    active = 0
    calls = []
    async def execute(identifier, trigger):
        nonlocal active
        assert active == 0
        active += 1
        calls.append((identifier, trigger))
        await asyncio.sleep(0)
        active -= 1
        return CheckinOutcome(CheckinStatus.SUCCESS, "ok")
    runner = type("Runner", (), {})()
    runner.execute = execute
    service = CheckinService(factory, runner, clock=clock)
    result = await service.trigger_all("agentrouter", trigger="bot")
    assert calls == [(first, "bot"), (second, "bot")]
    assert [item["account_id"] for item in result] == [first, second]
    assert all(item["status"] == "success" for item in result)


def test_custom_sites_validate_https_domains_and_update_in_place(env):
    sites = SiteService(env[0], env[1])
    first = sites.upsert_custom_site(key="custom", name="Custom", kind="newapi", base_url="https://CUSTOM.example/", backup_urls=["https://backup.example"], timezone="UTC")
    assert first["base_url"] == "https://custom.example"
    second = sites.upsert_custom_site(key="custom", name="Renamed")
    assert second["id"] == first["id"] and second["name"] == "Renamed"
    assert second["backup_urls"] == ("https://backup.example",)
    assert len(sites.list_sites()) == 3


@pytest.mark.parametrize("url", ["http://host.example", "https://user:secret@host.example", "https://host.example/path", "https://host.example?token=secret", "https://host.example#fragment", "https://127.0.0.1", "https://localhost", "https://bad_host.example", "https://-bad.example", "https://host.example:99999", "not a URL"])
def test_custom_site_invalid_origin_rejected(env, url):
    with pytest.raises(ValueError, match="HTTPS domain"):
        SiteService(env[0], env[1]).upsert_custom_site(key="custom", name="Custom", kind="newapi", base_url=url)


def test_active_claim_prevents_secret_rebinding_or_deletion(env):
    factory, _, clock, accounts = env
    identifier = create(accounts)["id"]
    with factory() as session:
        account = session.get(AccountModel, identifier)
        account.claim_token = "owned"
        account.running_until = clock() + timedelta(minutes=10)
        session.add(account)
        session.commit()
    with pytest.raises(ValueError, match="currently running"):
        accounts.set_credentials(identifier, {"auth_type": "session"})
    with pytest.raises(ValueError, match="currently running"):
        accounts.delete_account(identifier)


@pytest.mark.parametrize("method", ["custom", "runtime"])
@pytest.mark.parametrize("legacy_link", [False, True])
@pytest.mark.parametrize("phase,expired", [("claimed", False), ("submitted", False), ("submitted", True), ("claimed", True)])
def test_site_changes_fence_existing_claims_and_invalidate_only_expired_unsubmitted_owners(env, method, legacy_link, phase, expired):
    factory, box, clock, accounts = env
    sites = SiteService(factory, box, clock=clock)
    sites.upsert_custom_site(key="claimed-site", name="Claimed", kind="newapi", base_url="https://original.example")
    identifier = accounts.create_account(name="owner", site_key="claimed-site", credentials={"auth_type": "session"})["id"]
    with factory() as session:
        account = session.get(AccountModel, identifier)
        if legacy_link:
            account.site_id = None
        account.claim_token = "previous-owner"
        account.execution_phase = phase
        account.running_until = clock() + timedelta(minutes=-1 if expired else 10)
        session.add(account)
        session.commit()
    original = next(site for site in sites.list_sites() if site["key"] == "claimed-site")
    def update():
        if method == "custom":
            return sites.upsert_custom_site(key="claimed-site", base_url="https://replacement.example")
        return sites.update_site_runtime("claimed-site", proxy_url="https://proxy.example:8080")
    if expired and phase == "claimed":
        update()
        with factory() as session:
            assert session.get(AccountModel, identifier).claim_token is None
        runner = CheckinRunner(factory, box, clock=clock)
        assert not runner._renew(identifier, "previous-owner")
    else:
        message = "requires recovery" if expired else "currently running"
        with pytest.raises(ValueError, match=message):
            update()
        assert next(site for site in sites.list_sites() if site["key"] == "claimed-site") == original
        # An emergency pause remains legal even for an uncertain submitted run.
        assert not sites.update_site_runtime("claimed-site", enabled=False)["enabled"]


@pytest.mark.parametrize("proxy", [None, "", "http://localhost:8080", "https://proxy.example:443", "socks5://127.0.0.1:1080", "socks5h://[::1]:1080", "http://proxy-user:proxy-private@proxy.example:8080"])
def test_account_and_site_proxy_validation_and_redaction(env, proxy):
    factory, _, _, accounts = env
    created = create(accounts, proxy_override=proxy)
    assert created["proxy_override"] == ("http://proxy.example:8080" if proxy and "proxy-private" in proxy else proxy or None)
    with factory() as session:
        account = session.get(AccountModel, created["id"])
        assert account.proxy_override == created["proxy_override"]
        if proxy:
            assert env[1].decrypt(account.secret_cipher)["proxy_override"] == proxy
    sites = SiteService(factory, env[1])
    site = sites.upsert_custom_site(key="proxy-site", name="Proxy site", kind="newapi", base_url="https://custom.example", proxy_url=proxy)
    assert site["proxy_url"] == created["proxy_override"]
    serialized = json.dumps([accounts.list_accounts(), sites.list_sites()], default=str)
    assert "proxy-private" not in serialized and "proxy-user" not in serialized
    assert accounts.update_account(created["id"], proxy_override="")["proxy_override"] is None
    assert sites.upsert_custom_site(key="proxy-site", proxy_url=None)["proxy_url"] is None


@pytest.mark.parametrize("proxy", ["ftp://proxy.example", "http://", "http://proxy user:proxy-private@proxy.example", "http://bad host", "http://bad\nhost", "http://bad\x00host", "http://bad_host", "http://bad..host", "http://proxy.example:nope", "http://proxy.example:65536", "http://proxy.example:0", "http://proxy.example/path", "http://proxy.example?password=proxy-private", "http://proxy-user:proxy-private@", 123])
def test_invalid_proxy_rejected_without_mutation_or_secret_echo(env, proxy, caplog):
    factory, _, _, accounts = env
    identifier = create(accounts, proxy_override="http://original.example:8080")["id"]
    sites = SiteService(factory, env[1])
    sites.upsert_custom_site(key="proxy-site", name="Proxy site", kind="newapi", base_url="https://custom.example", proxy_url="http://original.example:8080")
    for operation in (lambda: accounts.create_account(name="invalid", site_key="anyrouter", proxy_override=proxy, credentials={"auth_type": "session"}),
                      lambda: accounts.update_account(identifier, proxy_override=proxy),
                      lambda: sites.upsert_custom_site(key="proxy-site", proxy_url=proxy)):
        with pytest.raises(ValueError) as error:
            operation()
        assert "proxy-private" not in str(error.value)
    assert accounts.get_account(identifier)["proxy_override"] == "http://original.example:8080"
    assert next(row for row in sites.list_sites() if row["key"] == "proxy-site")["proxy_url"] == "http://original.example:8080"
    assert "proxy-private" not in caplog.text


def test_builtin_site_runtime_settings_persist_encrypted_proxy_logout_and_enabled(env):
    from checkin_app.infra.models import SiteModel

    factory, box, _, _ = env
    sites = SiteService(factory, box)
    proxy = "socks5h://builtin-user:proxy-private@proxy.example:1080"
    updated = sites.update_site_runtime("agentrouter", proxy_url=proxy, logout_method="POST", enabled=False)
    assert updated["is_builtin"] is True
    assert updated["base_url"] == "https://ps.air-outer.com"
    assert updated["proxy_url"] == "socks5h://proxy.example:1080"
    assert updated["logout_method"] == "POST"
    assert updated["enabled"] is False
    with factory() as session:
        model = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
        assert model.proxy_url == "socks5h://proxy.example:1080"
        assert model.to_spec(box).proxy_url == proxy
        assert model.logout_method == "POST"
        assert model.enabled is False
    kept = sites.update_site_runtime("agentrouter", proxy_url="", logout_method="GET", enabled=True)
    assert kept["proxy_url"] == "socks5h://proxy.example:1080" and kept["logout_method"] == "GET" and kept["enabled"] is True
    cleared = sites.update_site_runtime("agentrouter", proxy_url=None)
    assert cleared["proxy_url"] is None
    with pytest.raises(ValueError):
        sites.update_site_runtime("agentrouter", base_url="https://evil.example")
    with pytest.raises(LookupError):
        sites.update_site_runtime("missing-site", enabled=False)
