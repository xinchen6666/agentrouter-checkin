"""Offline regressions for credential races, hard crashes and schema upgrades."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, inspect, text
from sqlmodel import Session, select

from checkin_app.core.runner import CheckinRunner, ClaimLostError
from checkin_app.core.scheduler import CheckinScheduler
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.migrations import MigrationError, _ADDITIONS
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, SessionState, VerificationEvidence

NOW = datetime(2026, 11, 29, 4, tzinfo=UTC)
PROXY = "socks5h://offline-user:offline-proxy-secret@proxy.example:1080"


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "state.db"))
    box = SecretBox(tmp_path / "state.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [NOW]
    service = AccountService(factory, box, clock=lambda: now[0])
    identifier = service.create_account(name="offline", site_key="agentrouter", jitter_seconds=0,
                                        credentials={"auth_type": "session", "cookies": {"session": "old"}})["id"]
    yield engine, factory, box, now, service, identifier
    engine.dispose()


def runner(env, **kwargs):
    return CheckinRunner(env[1], env[2], clock=lambda: env[3][0], site_interval=(0, 0), **kwargs)


@pytest.mark.parametrize("operation", ["credentials", "identity", "delete"])
def test_identity_write_and_claim_are_serialized_with_real_wal_barrier(env, operation):
    _, factory, box, _, service, identifier = env
    inspected, release, started = threading.Event(), threading.Event(), threading.Event()
    original = service._assert_idle
    def barrier(account, session):
        original(account, session)
        inspected.set()
        assert release.wait(5)
    service._assert_idle = barrier
    def change():
        if operation == "delete":
            service.delete_account(identifier)
        else:
            service.update_account(identifier, **({"site_key": "anyrouter"} if operation == "identity" else {}),
                                   credentials={"auth_type": "session", "cookies": {"session": "new"}})
    def claim():
        started.set()
        return runner(env)._claim(identifier, "racer")
    with ThreadPoolExecutor(2) as pool:
        changed = pool.submit(change)
        assert inspected.wait(5)
        claimed = pool.submit(claim)
        assert started.wait(5)
        assert not claimed.done()  # updater already owns SQLite's writer
        release.set()
        changed.result(5)
        if operation == "delete":
            with pytest.raises(LookupError):
                claimed.result(5)
        else:
            assert claimed.result(5)
            with factory() as session:
                account = session.get(AccountModel, identifier)
                assert account.credential_version == 2
                assert box.decrypt(account.secret_cipher)["cookies"] == {"session": "new"}
                assert account.site_key == ("anyrouter" if operation == "identity" else "agentrouter")


def test_expired_holder_cannot_save_rolled_session_after_identity_replacement(env):
    _, factory, box, now, service, identifier = env
    old = runner(env)
    assert old._claim(identifier, "old")
    with factory() as session:
        account = session.get(AccountModel, identifier)
        raw = box.decrypt(account.secret_cipher)
        version = account.credential_version
        spec = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one().to_spec()
    now[0] += timedelta(hours=1)
    service.set_credentials(identifier, {"auth_type": "session", "cookies": {"session": "replacement"}})
    with pytest.raises(ClaimLostError):
        old._persist(identifier, "old", "manual", spec, NOW, CheckinOutcome(CheckinStatus.SUCCESS, "old"), raw,
                     SessionState(cookies={"session": "rolled-old"}, verified=True), credential_version=version)
    with factory() as session:
        assert box.decrypt(session.get(AccountModel, identifier).secret_cipher)["cookies"]["session"] == "replacement"
        assert not session.exec(select(RunLogModel)).all()


_CRASH = '''
import asyncio, os, sys
from pathlib import Path
from datetime import UTC, datetime
from sqlmodel import Session
from checkin_app.infra.db import create_db_engine
from checkin_app.infra.secrets import SecretBox
from checkin_app.core.runner import CheckinRunner
engine = create_db_engine(sys.argv[1])
factory = lambda: Session(engine, expire_on_commit=False)
async def provider(*args, **kwargs):
    Path(sys.argv[4]).write_text("one remote write")
    os._exit(23)
r = CheckinRunner(factory, SecretBox(sys.argv[2], create=False), clock=lambda: datetime(2026,11,29,4,tzinfo=UTC), run_checkin_fn=provider, site_interval=(0,0))
if sys.argv[5] == "claimed":
    r._claim(int(sys.argv[3]), "crashed", "cron")
    os._exit(23)
asyncio.run(r.execute(int(sys.argv[3]), "cron"))
'''


@pytest.mark.parametrize("phase", ["claimed", "submitted"])
async def test_real_subprocess_os_exit_recovers_without_replaying_submitted(env, tmp_path, phase):
    engine, factory, box, now, _, identifier = env
    marker = tmp_path / "remote-write.txt"
    import checkin_app.core.runner as module
    child_env = {"PYTHONPATH": str(Path(module.__file__).parents[2]), "PATH": os.environ.get("PATH", "")}
    result = subprocess.run([sys.executable, "-c", _CRASH, str(engine.url), str(box.key_path), str(identifier), str(marker), phase],
                            env=child_env, cwd=tmp_path, capture_output=True, timeout=20)
    assert result.returncode == 23, result.stderr.decode()
    assert marker.exists() == (phase == "submitted")
    now[0] += timedelta(minutes=20)
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "new"))
    r = runner(env, run_checkin_fn=provider)
    scheduler = CheckinScheduler(factory, r, clock=lambda: now[0])
    for _ in range(2):
        tasks = await scheduler.tick()
        if tasks:
            await asyncio.gather(*tasks)
    with factory() as session:
        account = session.get(AccountModel, identifier)
        logs = session.exec(select(RunLogModel)).all()
        notices = session.exec(select(NotificationOutboxModel)).all()
        assert len(logs) == len(notices) == 1
        assert account.claim_token is None
        if phase == "submitted":
            assert account.manual_hold and account.last_status == "unverified"
            assert logs[0].evidence["extra"]["crash_recovery"]
            assert notices[0].payload["status"] == "unverified"
            provider.assert_not_awaited()
        else:
            assert not account.manual_hold
            provider.assert_awaited_once()


def test_recovery_rollback_preserves_submitted_lease_for_one_later_recovery(env):
    _, factory, _, now, _, identifier = env
    r = runner(env)
    r._claim(identifier, "crash", "bot")
    r._submitted(identifier, "crash", 1, NOW)
    now[0] += timedelta(hours=1)
    def broken(*args):
        raise RuntimeError("offline failure")
    event.listen(NotificationOutboxModel, "before_insert", broken)
    try:
        with pytest.raises(RuntimeError):
            r.recover_expired()
    finally:
        event.remove(NotificationOutboxModel, "before_insert", broken)
    with factory() as session:
        assert session.get(AccountModel, identifier).execution_phase == "submitted"
        assert not session.exec(select(RunLogModel)).all()
    r.recover_expired()
    r.recover_expired()
    with factory() as session:
        assert len(session.exec(select(RunLogModel)).all()) == 1
        assert len(session.exec(select(NotificationOutboxModel)).all()) == 1


def legacy_database(env, *, proxy=True, active=False):
    engine, factory, box, _, _, identifier = env
    with factory() as session:
        account = session.get(AccountModel, identifier)
        account.proxy_override = PROXY if proxy else None
        if active:
            account.claim_token, account.claimed_at, account.running_until = "legacy", NOW, NOW
        site = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
        site.proxy_url = PROXY if proxy else None
        site.name = "User customized seed"
        custom = SiteModel(key="custom", name="Custom", kind="newapi", base_url="https://custom.example", proxy_url=PROXY if proxy else None)
        session.add_all([account, site, custom])
        session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="success", started_at=NOW,
                                evidence={"date": "2026-11-28"}, reward=5))
        session.commit()
    # Produce an actual old schema, without importing any baseline/PoC modules.
    with engine.begin() as connection:
        for name in ("ix_run_logs_business_date", "ix_runs_site_day_account", "ix_outbox_channel_attempt", "ix_accounts_enabled_due"):
            connection.exec_driver_sql(f'DROP INDEX IF EXISTS "{name}"')
        for table, columns in _ADDITIONS.items():
            for column in columns:
                connection.exec_driver_sql(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
        connection.exec_driver_sql("DROP TABLE bot_messages")
        connection.exec_driver_sql("DELETE FROM app_settings WHERE key='schema_version'")
    return engine


@pytest.mark.parametrize("failure", ["missing", "wrong", "interrupted"])
def test_legacy_upgrade_is_atomic_on_missing_key_wrong_key_or_interruption(env, tmp_path, failure):
    engine = legacy_database(env)
    box = None if failure == "missing" else SecretBox(tmp_path / "wrong.key") if failure == "wrong" else env[2]
    def interrupt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE sites SET proxy_cipher"):
            raise RuntimeError("simulated interruption")
    if failure == "interrupted":
        event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(MigrationError):
            init_db(engine, box)
    finally:
        if failure == "interrupted":
            event.remove(engine, "before_cursor_execute", interrupt)
    with engine.connect() as connection:
        assert "credential_version" not in {c["name"] for c in inspect(connection).get_columns("accounts")}
        assert connection.execute(text("SELECT proxy_override FROM accounts")).scalar() == PROXY
        assert "bot_messages" not in inspect(connection).get_table_names()
    init_db(engine, env[2])


async def test_legacy_proxy_upgrade_idempotent_seed_preserved_and_submitted_held(env):
    engine = legacy_database(env, active=True)
    init_db(engine, env[2])
    with env[1]() as session:
        account = session.get(AccountModel, env[5])
        cipher = account.secret_cipher
        assert account.proxy_override == "socks5h://proxy.example:1080"
        assert env[2].decrypt(cipher)["proxy_override"] == PROXY
        sites = session.exec(select(SiteModel)).all()
        assert next(s for s in sites if s.key == "agentrouter").name == "User customized seed"
        for site in sites:
            if site.key != "anyrouter":
                assert site.proxy_url == "socks5h://proxy.example:1080"
                assert site.to_spec(env[2]).proxy_url == PROXY
        run = session.exec(select(RunLogModel)).one()
        assert run.business_date == "2026-11-28"
    init_db(engine, env[2])
    with env[1]() as session:
        assert session.get(AccountModel, env[5]).secret_cipher == cipher
    env[3][0] += timedelta(hours=1)
    provider = AsyncMock()
    r = runner(env, run_checkin_fn=provider)
    r.recover_expired()
    assert await r.execute(env[5]) == "manual_hold"
    provider.assert_not_awaited()


def test_legacy_no_proxy_upgrade_needs_no_key(env):
    engine = legacy_database(env, proxy=False)
    init_db(engine)
    with env[1]() as session:
        assert session.get(AccountModel, env[5]).credential_version == 1


async def test_proxy_cipher_priority_preservation_clear_and_runtime_redaction(env):
    _, factory, box, _, accounts, identifier = env
    sites = SiteService(factory, box)
    custom = sites.upsert_custom_site(key="custom", name="Custom", kind="newapi", base_url="https://custom.example", proxy_url=PROXY)
    accounts.update_account(identifier, site_key="custom", credentials={"auth_type": "session", "cookies": {"session": "a"}})
    calls = []
    async def provider(spec, credentials, **kwargs):
        calls.append((spec.proxy_url, kwargs["proxy"]))
        return CheckinOutcome(CheckinStatus.UNVERIFIED, PROXY + " offline-user offline-proxy-secret")
    r = runner(env, run_checkin_fn=provider)
    result = await r.execute(identifier)
    assert "offline-proxy-secret" not in result.message and "offline-user" not in result.message
    assert calls[-1] == (PROXY, None)
    override = "http://account-user:account-secret@override.example:8000"
    accounts.update_account(identifier, proxy_override=override)
    accounts.set_credentials(identifier, {"auth_type": "session", "cookies": {"session": "b"}})
    await r.execute(identifier)
    assert calls[-1] == (PROXY, override)
    accounts.update_account(identifier, proxy_override=None)
    await r.execute(identifier)
    assert calls[-1] == (PROXY, None)
    assert sites.upsert_custom_site(key="custom", name="Renamed", proxy_url="")["proxy_url"] == custom["proxy_url"]
    with factory() as session:
        account = session.get(AccountModel, identifier)
        assert account.proxy_override is None
        site = session.exec(select(SiteModel).where(SiteModel.key == "custom")).one()
        assert site.to_spec(box).proxy_url == PROXY
        for run in session.exec(select(RunLogModel)).all():
            assert "offline-proxy-secret" not in json.dumps(run.model_dump(), default=str)
        for notice in session.exec(select(NotificationOutboxModel)).all():
            assert "offline-proxy-secret" not in json.dumps(notice.payload)
    assert sites.upsert_custom_site(key="custom", proxy_url=None)["proxy_url"] is None


async def test_old_evidence_finishes_next_day_stats_outbox_and_next_scheduler(env):
    _, factory, _, now, _, identifier = env
    now[0] = datetime(2026, 11, 29, 15, 59, 59, tzinfo=UTC)
    async def provider(*args, **kwargs):
        now[0] += timedelta(seconds=2)
        return CheckinOutcome(CheckinStatus.SUCCESS, "confirmed old day", verification=VerificationEvidence(
            log_confirmed_today=True, reward_confirmed=25, business_date="2026-11-29", date_source="ledger_created_at"))
    r = runner(env, run_checkin_fn=provider)
    await r.execute(identifier)
    checkins = CheckinService(factory, r, clock=lambda: now[0])
    assert checkins.get_stats()["success"] == 0
    assert checkins.get_stats()["total_reward"] == 25
    with factory() as session:
        account = session.get(AccountModel, identifier)
        assert account.last_success_date == "2026-11-29"
        assert session.exec(select(RunLogModel)).one().business_date == "2026-11-29"
        assert session.exec(select(NotificationOutboxModel)).one().payload["date"] == "2026-11-29"
        account.next_run_at = now[0]
        session.add(account)
        session.commit()
    next_provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "next day", verification=VerificationEvidence(business_date="2026-11-30")))
    scheduler = CheckinScheduler(factory, runner(env, run_checkin_fn=next_provider), clock=lambda: now[0])
    await asyncio.gather(*await scheduler.tick())
    next_provider.assert_awaited_once()
    assert checkins.get_stats()["success"] == 1


@pytest.mark.parametrize("evidence_date,expected", [(None, CheckinStatus.UNVERIFIED), ("2026-11-29", CheckinStatus.SUCCESS)])
async def test_cross_midnight_without_verified_date_cannot_guess_success(env, evidence_date, expected):
    env[3][0] = datetime(2026, 11, 29, 15, 59, 59, tzinfo=UTC)
    async def provider(*args, **kwargs):
        env[3][0] += timedelta(seconds=2)
        return CheckinOutcome(CheckinStatus.SUCCESS, "maybe", verification=VerificationEvidence(business_date=evidence_date))
    assert (await runner(env, run_checkin_fn=provider).execute(env[5])).status == expected
    init_db(env[0], env[2])
    with env[1]() as session:
        run = session.exec(select(RunLogModel)).one()
        assert run.business_date == evidence_date  # restart cannot fabricate a date


async def test_same_site_queue_crosses_midnight_uses_actual_provider_start(env):
    _, factory, box, now, accounts, first = env
    second = accounts.create_account(name="queued", site_key="agentrouter", jitter_seconds=0, credentials={"auth_type": "session"})["id"]
    now[0] = datetime(2026, 11, 29, 15, 59, 59, tzinfo=UTC)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async def provider(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return CheckinOutcome(CheckinStatus.SUCCESS, "confirmed")
    r = runner(env, run_checkin_fn=provider)
    a = asyncio.create_task(r.execute(first))
    await entered.wait()
    b = asyncio.create_task(r.execute(second))
    await asyncio.sleep(0)
    now[0] += timedelta(seconds=2)
    release.set()
    results = await asyncio.gather(a, b)
    assert results[0].status == CheckinStatus.UNVERIFIED
    assert results[1].status == CheckinStatus.SUCCESS
    with factory() as session:
        queued = session.exec(select(RunLogModel).where(RunLogModel.account_id == second)).one()
        assert queued.business_date == "2026-11-30"
        assert queued.started_at < queued.provider_started_at


@pytest.mark.parametrize("proxy", [None, PROXY])
def test_corrupt_credentials_can_only_be_replaced_with_explicit_proxy_decision(env, proxy):
    _, factory, box, _, accounts, identifier = env
    with factory() as session:
        account = session.get(AccountModel, identifier)
        account.secret_cipher = b"damaged-ciphertext"
        session.add(account)
        session.commit()
    replacement = {"auth_type": "session", "cookies": {"session": "recovered"}}
    with pytest.raises(ValueError, match="Unable to read existing credentials"):
        accounts.set_credentials(identifier, replacement)
    accounts.update_account(identifier, credentials=replacement, proxy_override=proxy)
    with factory() as session:
        account = session.get(AccountModel, identifier)
        payload = box.decrypt(account.secret_cipher)
        assert payload["cookies"] == {"session": "recovered"}
        assert payload["proxy_override"] == proxy
        assert account.credential_version == 2
