"""Durable batch acceptance, parallel site workers, observers and non-replay."""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, select

from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.batches import BatchItemModel, BatchRunModel
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import BalanceSnapshot, CheckinOutcome, CheckinStatus, VerificationEvidence

PRIVATE = "private-batch-secret-not-for-public-results"


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "batch.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "batch.key")
    clock = lambda: datetime(2026,12,2,4,tzinfo=UTC)
    accounts = AccountService(factory, box, clock=clock)
    yield factory, box, clock, accounts
    engine.dispose()


def add(env, site="agentrouter"):
    return env[3].create_account(name="test", site_key=site, jitter_seconds=0,
                                credentials={"auth_type":"password", "username":"owner@example.test", "password":PRIVATE})["id"]


def service(env, provider):
    return CheckinService(env[0], CheckinRunner(env[0], env[1], clock=env[2], site_interval=(0,0), run_checkin_fn=provider), clock=env[2])


def confirmed():
    return CheckinOutcome(CheckinStatus.SUCCESS, "confirmed " + PRIVATE, balance_before=BalanceSnapshot(10,2),
                          balance_after=BalanceSnapshot(35,2), balance_delta=25,
                          verification=VerificationEvidence(log_confirmed_today=True,reward_confirmed=25))


async def test_batch_returns_before_completion_and_runs_cross_site_but_same_site_serial(env):
    first, second, third = add(env), add(env), add(env,"anyrouter")
    entered, release = asyncio.Event(), asyncio.Event()
    calls, active, peak = [], set(), 0
    async def provider(site, *args, **kwargs):
        nonlocal peak
        assert site.key not in active
        active.add(site.key)
        calls.append(site.key)
        peak = max(peak,len(active))
        if len(active) == 2:
            entered.set()
        await release.wait()
        active.remove(site.key)
        return confirmed()
    checkins = service(env,provider)
    job = await asyncio.wait_for(checkins.submit_batch(request_id="parallel-operation-123"),timeout=0.5)
    assert job["total"] == 3 and job["completed"] == 0 and job["status"] == "queued"
    await asyncio.wait_for(entered.wait(),timeout=1)
    assert peak == 2 and calls.count("agentrouter") == calls.count("anyrouter") == 1
    assert checkins.get_batch(job["id"])["completed"] == 0
    release.set()
    finished = await asyncio.wait_for(checkins.wait_batch(job["id"]),timeout=1)
    assert finished["status"] == "completed" and finished["completed"] == 3
    assert finished["counts"]["success"] == 3 and finished["reward"] == 75
    assert [item["account_id"] for item in finished["results"]] == [first,second,third]
    assert PRIVATE not in json.dumps(finished,default=str)
    await checkins.stop()


async def test_batch_obeys_runner_global_three_slot_cap_across_many_sites(env):
    sites = SiteService(env[0], env[1])
    keys = ["agentrouter", "anyrouter"]
    for index in range(4):
        key = f"parallel-{index}"
        sites.upsert_custom_site(key=key, name=key, kind="newapi", base_url=f"https://parallel-{index}.example")
        keys.append(key)
    for key in keys:
        add(env, key)
    entered, release = asyncio.Event(), asyncio.Event()
    active, peak, calls = 0, 0, 0
    async def provider(*args, **kwargs):
        nonlocal active, peak, calls
        active += 1
        calls += 1
        peak = max(peak, active)
        if active == 3:
            entered.set()
        try:
            await release.wait()
            return confirmed()
        finally:
            active -= 1
    checkins = service(env, provider)
    try:
        job = await checkins.submit_batch()
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert peak == calls == 3
        release.set()
        final = await asyncio.wait_for(checkins.wait_batch(job["id"]), timeout=2)
        assert peak == 3 and calls == final["completed"] == 6
    finally:
        release.set()
        await checkins.stop()


async def test_submit_duplicate_id_and_get_never_dispatch_again_even_after_restart(env):
    identifier = add(env)
    provider = AsyncMock(side_effect=lambda *args,**kwargs: confirmed())
    checkins = service(env,provider)
    first = await checkins.submit_batch(account_id=identifier,request_id="duplicate-operation-123")
    second = await checkins.submit_batch(account_id=identifier,request_id="duplicate-operation-123")
    assert first["id"] == second["id"]
    finished = await checkins.wait_batch(first["id"])
    for _ in range(3):
        assert checkins.get_batch(first["id"])["status"] == "completed"
    restarted = service(env,provider)
    restarted.recover_batches()
    third = await restarted.submit_batch(account_id=identifier,request_id="duplicate-operation-123")
    assert third["id"] == first["id"] and third["reward"] == finished["reward"] == 25
    provider.assert_awaited_once()
    with pytest.raises(ValueError,match="another operation"):
        await restarted.submit_batch(request_id="duplicate-operation-123")
    await checkins.stop()
    await restarted.stop()


async def test_observer_cancellation_does_not_cancel_accepted_execution(env):
    add(env)
    started, release = asyncio.Event(), asyncio.Event()
    async def provider(*args,**kwargs):
        started.set()
        await release.wait()
        return confirmed()
    checkins = service(env,provider)
    job = await checkins.submit_batch()
    await started.wait()
    observer = asyncio.create_task(checkins.wait_batch(job["id"]))
    await asyncio.sleep(0)
    observer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await observer
    assert checkins.get_batch(job["id"])["status"] == "running"
    release.set()
    assert (await checkins.wait_batch(job["id"]))["status"] == "completed"
    await checkins.stop()


async def test_shutdown_records_uncertain_submission_and_never_replays_queued_items(env):
    first, second = add(env),add(env)
    entered = asyncio.Event()
    async def provider(*args,**kwargs):
        entered.set()
        await asyncio.Event().wait()
    checkins = service(env,provider)
    job = await checkins.submit_batch(request_id="shutdown-operation-123")
    await entered.wait()
    await checkins.stop()
    snapshot = checkins.get_batch(job["id"])
    assert snapshot["status"] == "interrupted" and snapshot["completed"] == 2
    assert snapshot["reward_known"] == 0 and snapshot["reward_unknown"] == 2
    assert snapshot["balance_known"] == 0 and all(result["reward_known"] is False for result in snapshot["results"])
    with env[0]() as session:
        runs = session.exec(select(RunLogModel)).all()
        assert len(runs) == 1 and runs[0].account_id == first and runs[0].status == "unverified"
        assert session.get(AccountModel,second).last_status is None
        assert all(session.get(AccountModel,identifier).claim_token is None for identifier in (first,second))
    provider2 = AsyncMock()
    restarted = service(env,provider2)
    restarted.recover_batches()
    same = await restarted.submit_batch(request_id="shutdown-operation-123")
    assert same["id"] == job["id"] and same["status"] == "interrupted"
    provider2.assert_not_called()
    await restarted.stop()


async def test_recovery_of_a_hard_crashed_job_is_read_only_non_dispatching(env):
    identifier = add(env)
    request = "hard-crash-operation-123"
    with env[0]() as session:
        session.add(BatchRunModel(id="crashed",request_key=hashlib.sha256(request.encode()).hexdigest(),
                                 scope={"site_key":None,"account_id":None,"trigger":"manual"},trigger="manual",status="running"))
        session.flush()
        session.add(BatchItemModel(batch_id="crashed",account_id=identifier,site_key="agentrouter",status="queued"))
        session.commit()
    provider = AsyncMock()
    checkins = service(env,provider)
    checkins.recover_batches()
    assert checkins.get_batch("crashed")["status"] == "interrupted"
    assert (await checkins.submit_batch(request_id=request))["id"] == "crashed"
    assert (await checkins.wait_batch("crashed"))["completed"] == 1
    snapshot = checkins.get_batch("crashed")
    assert snapshot["reward_known"] == 0 and snapshot["reward_unknown"] == 1
    assert snapshot["results"][0]["reward_known"] is False
    provider.assert_not_called()
    await checkins.stop()


async def test_snapshot_filters_disabled_sites_accounts_and_hold_and_fences_active_deletion(env):
    first,paused,held,other = add(env),add(env),add(env),add(env,"anyrouter")
    env[3].pause(paused)
    with env[0]() as session:
        account = session.get(AccountModel,held)
        account.manual_hold = True
        session.add(account)
        session.commit()
    SiteService(env[0],env[1]).update_site_runtime("anyrouter",enabled=False)
    provider = AsyncMock(side_effect=lambda *args,**kwargs: confirmed())
    checkins = service(env,provider)
    job = await checkins.submit_batch()
    assert [item["account_id"] for item in job["items"]] == [first]
    # Acceptance and deletion use the same write lock. A queued numeric ID must
    # not be deleted/reused before its accepted work has settled.
    with pytest.raises(ValueError, match="active batch"):
        env[3].delete_account(first)
    finished = await checkins.wait_batch(job["id"])
    assert finished["completed"] == 1 and finished["reward"] == 25
    provider.assert_awaited_once()
    env[3].delete_account(first)
    assert checkins.get_batch(job["id"])["reward"] == 25
    await checkins.stop()


@pytest.mark.parametrize("operation", ["delete", "credentials", "auth_type", "site_key", "site_id", "proxy_override", "clear_hold"])
async def test_queued_highest_id_cannot_be_reused_or_sensitive_rebound(env, operation):
    first, second = add(env), add(env)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def provider(site, credentials, **kwargs):
        calls.append((site.key, credentials.password))
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return confirmed()
    checkins = service(env, provider)
    operation_id = "identity-fencing-operation-123"
    try:
        job = await checkins.submit_batch(request_id=operation_id)
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert checkins.get_batch(job["id"])["items"][1]["status"] == "queued"
        with env[0]() as session:
            original = session.get(AccountModel, second)
            cipher, version = original.secret_cipher, original.credential_version
            assert original.claim_token is None
        replacement = {"auth_type": "session", "cookies": {"session": PRIVATE + "-replacement"}}
        with pytest.raises(ValueError, match="active batch"):
            if operation == "delete":
                env[3].delete_account(second)
            elif operation == "credentials":
                env[3].set_credentials(second, replacement)
            elif operation == "clear_hold":
                env[3].clear_manual_hold(second)
            elif operation == "auth_type":
                env[3].update_account(second, auth_type="session", credentials=replacement)
            elif operation == "site_key":
                env[3].update_account(second, site_key="anyrouter", credentials=replacement)
            elif operation == "site_id":
                target = next(site for site in SiteService(env[0], env[1]).list_sites() if site["key"] == "anyrouter")
                env[3].update_account(second, site_id=target["id"], credentials=replacement)
            else:
                env[3].update_account(second, proxy_override="https://proxy.example:8080")
        with env[0]() as session:
            unchanged = session.get(AccountModel, second)
            assert unchanged.secret_cipher == cipher and unchanged.credential_version == version
            assert unchanged.site_key == "agentrouter" and unchanged.enabled
        release.set()
        final = await asyncio.wait_for(checkins.wait_batch(job["id"]), timeout=1)
        assert final["counts"] == {"success": 2} and calls == [("agentrouter", PRIVATE)] * 2
        # Historical public snapshots can survive deletion and even SQLite ID
        # reuse after completion. A repost still observes the OLD settled job.
        env[3].delete_account(second)
        replacement_id = env[3].create_account(name="new identity", site_key="agentrouter",
                                             credentials={"auth_type": "password", "password": PRIVATE + "-new"})["id"]
        assert replacement_id == second
        repeated = await checkins.submit_batch(request_id=operation_id)
        assert repeated["id"] == job["id"] and repeated["reward"] == 50
        assert len(calls) == 2
    finally:
        release.set()
        await checkins.stop()


@pytest.mark.parametrize("scope", ["account", "site"])
async def test_pause_still_stops_queued_targets_without_provider_calls(env, scope):
    first, second = add(env), add(env)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def provider(*args, **kwargs):
        calls.append(True)
        entered.set()
        await release.wait()
        return confirmed()
    checkins = service(env, provider)
    try:
        job = await checkins.submit_batch()
        await asyncio.wait_for(entered.wait(), timeout=1)
        if scope == "account":
            assert not env[3].pause(second)["enabled"]
        else:
            assert not SiteService(env[0], env[1]).update_site_runtime("agentrouter", enabled=False)["enabled"]
        release.set()
        final = await asyncio.wait_for(checkins.wait_batch(job["id"]), timeout=1)
        assert final["counts"] == {"success": 1, "paused": 1} and len(calls) == 1
        assert final["reward_known"] == final["reward_unknown"] == 1
        assert final["results"][1]["reward_known"] is False
    finally:
        release.set()
        await checkins.stop()


@pytest.mark.parametrize("fields", [
    {"base_url": "https://replacement.example"}, {"backup_urls": ["https://backup.example"]},
    {"kind": "agentrouter"}, {"login_path": "/new-login"}, {"login_api_path": "/new-api-login"},
    {"logout_api_path": "/new-logout"}, {"logout_method": "POST"}, {"sign_in_path": "/new-sign-in"},
    {"user_info_path": "/new-user"}, {"checkin_log_path": "/new-log"}, {"api_user_header": "new-user-header"},
    {"quota_per_unit": 1000}, {"timezone": "UTC"}, {"waf_cookie_names": ["new-challenge"]},
    {"proxy_url": "http://proxy.example:8080"},
])
async def test_site_configuration_cannot_redirect_or_change_active_batch(env, fields):
    sites = SiteService(env[0], env[1], clock=env[2])
    original = sites.upsert_custom_site(key="batch-custom", name="Custom", kind="newapi", base_url="https://original.example")
    add(env, "batch-custom")
    provider = AsyncMock(side_effect=lambda *args, **kwargs: confirmed())
    checkins = service(env, provider)
    try:
        job = await checkins.submit_batch()
        # Not even a runner claim exists yet: the accepted site snapshot itself
        # fences destination, protocol, proxy and date/reward interpretation.
        with pytest.raises(ValueError, match="active batch"):
            sites.upsert_custom_site(key="batch-custom", enabled=False, **fields)
        assert next(site for site in sites.list_sites() if site["key"] == "batch-custom") == original
        renamed = sites.upsert_custom_site(key="batch-custom", name="Display only")
        assert renamed["name"] == "Display only"
        await checkins.wait_batch(job["id"])
        provider.assert_awaited_once()
        assert provider.await_args.args[0].base_url == "https://original.example"
        sites.upsert_custom_site(key="batch-custom", **fields)
    finally:
        await checkins.stop()


@pytest.mark.parametrize("fields", [{"proxy_url": "http://proxy.example:8080"}, {"logout_method": "POST"}])
async def test_runtime_site_connection_changes_are_fenced_but_disable_is_allowed(env, fields):
    add(env)
    provider = AsyncMock(side_effect=lambda *args, **kwargs: confirmed())
    checkins = service(env, provider)
    sites = SiteService(env[0], env[1], clock=env[2])
    try:
        job = await checkins.submit_batch()
        with pytest.raises(ValueError, match="active batch"):
            sites.update_site_runtime("agentrouter", enabled=False, **fields)
        assert next(site for site in sites.list_sites() if site["key"] == "agentrouter")["enabled"]
        sites.update_site_runtime("agentrouter", enabled=False, proxy_url="", logout_method="GET")
        final = await checkins.wait_batch(job["id"])
        assert final["counts"] == {"paused": 1} and final["reward_unknown"] == 1
        provider.assert_not_called()
        sites.update_site_runtime("agentrouter", **fields)
    finally:
        await checkins.stop()


async def test_real_repeat_reward_is_deduplicated_and_unknown_rewards_are_not_claimed(env):
    identifier = add(env)
    provider = AsyncMock(side_effect=lambda *args,**kwargs: confirmed())
    checkins = service(env,provider)
    first = await checkins.submit_batch(account_id=identifier)
    assert (await checkins.wait_batch(first["id"]))["reward"] == 25
    second = await checkins.submit_batch(account_id=identifier)
    final = await checkins.wait_batch(second["id"])
    assert final["reward"] == 0 and final["results"][0]["reward_known"] is True
    provider.return_value = CheckinOutcome(CheckinStatus.SUCCESS,"ledger without amount",verification=VerificationEvidence(log_confirmed_today=True))
    provider.side_effect = None
    third = await checkins.submit_batch(account_id=identifier)
    unknown = await checkins.wait_batch(third["id"])
    assert unknown["reward_unknown"] == 1 and unknown["results"][0]["reward_known"] is False
    assert unknown["reward"] == 0
    await checkins.stop()


async def test_shutdown_before_worker_start_records_unknown_amount_without_dispatch(env):
    add(env)
    provider = AsyncMock()
    checkins = service(env, provider)
    job = await checkins.submit_batch()
    await checkins.stop()
    final = checkins.get_batch(job["id"])
    assert final["status"] == "interrupted" and final["completed"] == 1
    assert final["reward_known"] == 0 and final["reward_unknown"] == 1
    assert final["balance_known"] == 0 and final["results"][0]["reward_known"] is False
    provider.assert_not_called()


@pytest.mark.parametrize("failure", [False, True])
async def test_non_outcome_or_exception_result_has_unknown_reward_and_never_leaks_details(env, failure):
    identifier = add(env)
    execute = AsyncMock(side_effect=RuntimeError(PRIVATE)) if failure else AsyncMock(return_value="already_running")
    runner = type("Runner", (), {"execute": execute})()
    checkins = CheckinService(env[0], runner, clock=env[2])
    try:
        job = await checkins.submit_batch()
        final = await checkins.wait_batch(job["id"])
        assert final["reward_known"] == 0 and final["reward_unknown"] == 1
        assert final["results"][0]["reward_known"] is False
        assert final["results"][0]["account_id"] == identifier
        assert PRIVATE not in json.dumps(final, default=str)
        execute.assert_awaited_once()
    finally:
        await checkins.stop()


async def test_active_jobs_and_request_ids_are_bounded(env):
    identifier = add(env)
    provider = AsyncMock(side_effect=lambda *args,**kwargs: confirmed())
    checkins = service(env,provider)
    for invalid in ("short", "bad/id-but-long-enough", "x"*129):
        with pytest.raises(ValueError):
            await checkins.submit_batch(request_id=invalid)
    with pytest.raises(LookupError):
        await checkins.submit_batch(site_key="missing-site")
    with pytest.raises(ValueError):
        await checkins.submit_batch(account_id=identifier,site_key="agentrouter")
    checkins._batches.max_active = 1
    first = await checkins.submit_batch()
    with pytest.raises(ValueError,match="active"):
        await checkins.submit_batch()
    await checkins.wait_batch(first["id"])
    await checkins.stop()
