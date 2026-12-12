"""D-01/D-06/D-12: deterministic site-local schedules and restart behaviour."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, select

from checkin_app.core.runner import CheckinRunner
from checkin_app.core.scheduler import CheckinScheduler, as_utc, avoid_peak, next_run_time, site_today
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, SiteSpec


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "scheduler.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "scheduler.key")
    now = [datetime(2026, 11, 29, 4, 0, tzinfo=UTC)]
    with factory() as session:
        account = AccountModel(name="demo", site_key="agentrouter", jitter_seconds=0, secret_cipher=box.encrypt({"auth_type": "session", "cookies": {"session": "private"}}))
        session.add(account)
        session.commit()
        account_id = account.id
    yield factory, box, lambda: now[0], account_id, now
    engine.dispose()


def scheduler_for(env, provider=None, **kwargs):
    runner = CheckinRunner(env[0], env[1], run_checkin_fn=provider or AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "ok")), clock=env[2], site_interval=(0, 0))
    return CheckinScheduler(env[0], runner, clock=env[2], **kwargs)


async def tick_and_wait(scheduler):
    tasks = await scheduler.tick()
    if tasks:
        await asyncio.gather(*tasks)
    return tasks


async def test_site_timezone_day_cutover_and_catchup(env):
    factory, box, _, account_id, now = env
    now[0] = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)  # 上海次日 01:30。
    with factory() as session:
        account = session.get(AccountModel, account_id)
        account.last_success_date = "2026-11-28"
        account.next_run_at = datetime(2026, 11, 29, 17, 0, tzinfo=UTC)
        utc_site = SiteModel(key="utc-site", name="UTC", kind="newapi", base_url="https://utc.test", timezone="UTC")
        session.add(account)
        session.add(utc_site)
        session.flush()
        utc = AccountModel(name="UTC", site_id=utc_site.id, last_success_date="2026-11-28", jitter_seconds=0, secret_cipher=box.encrypt({"auth_type": "session"}), next_run_at=datetime(2026, 11, 29, 1, 0, tzinfo=UTC))
        session.add(utc)
        session.commit()
        utc_id = utc.id
    scheduler = scheduler_for(env)
    assert len(await tick_and_wait(scheduler)) == 1
    with factory() as session:
        run = session.exec(select(RunLogModel)).one()
        assert run.account_id == account_id and run.trigger == "catchup"
        assert session.get(AccountModel, account_id).last_success_date == "2026-11-29"
        assert session.get(AccountModel, utc_id).last_success_date == "2026-11-28"


async def test_catchup_not_before_site_cron(env):
    env[4][0] = datetime(2026, 11, 28, 16, 30, tzinfo=UTC)  # 00:30，未到 01:00。
    scheduler = scheduler_for(env)
    assert await tick_and_wait(scheduler) == []
    with env[0]() as session:
        assert as_utc(session.get(AccountModel, env[3]).next_run_at) == datetime(2026, 11, 28, 17, 0, tzinfo=UTC)


@pytest.mark.parametrize("status", [CheckinStatus.SUCCESS, CheckinStatus.ALREADY])
async def test_successful_today_never_automatically_repeats(env, status):
    provider = AsyncMock(return_value=CheckinOutcome(status, "ok"))
    scheduler = scheduler_for(env, provider)
    assert len(await tick_and_wait(scheduler)) == 1
    for _ in range(3):
        assert await tick_and_wait(scheduler) == []
    provider.assert_awaited_once()
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        account.next_run_at = env[2]() - timedelta(seconds=1)
        session.add(account)
        session.commit()
    assert await tick_and_wait(scheduler) == []
    provider.assert_awaited_once()


async def test_persisted_next_run_survives_restart_and_jitter_is_not_bypassed(env):
    now = env[2]()
    scheduled = now + timedelta(minutes=12)
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        account.next_run_at = scheduled
        session.add(account)
        session.commit()
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "ok"))
    first = scheduler_for(env, provider)
    assert await tick_and_wait(first) == []
    restarted = scheduler_for(env, provider)
    assert await tick_and_wait(restarted) == []
    with env[0]() as session:
        assert as_utc(session.get(AccountModel, env[3]).next_run_at) == scheduled
    env[4][0] = scheduled
    assert len(await tick_and_wait(restarted)) == 1
    provider.assert_awaited_once()


@pytest.mark.parametrize("hour", [10, 19])
@pytest.mark.parametrize("offset", [-600, -1, 0, 599, 600])
def test_beijing_peak_window_moves_forward(hour, offset):
    peak = datetime(2026, 11, 29, hour - 8, 0, tzinfo=UTC)
    assert avoid_peak(peak + timedelta(seconds=offset)) == peak + timedelta(minutes=10, seconds=1)


def test_cron_timezone_jitter_then_peak_avoidance():
    site = SiteSpec("custom", "test", "newapi", "https://test.example", timezone="UTC")
    account = AccountModel(name="test", site_key="custom", cron_expr="0 2 * * *", jitter_seconds=600, secret_cipher=b"cipher")
    class FixedRandom:
        @staticmethod
        def randint(start, stop):
            assert (start, stop) == (0, 600)
            return 10
    scheduled = next_run_time(account, site, datetime(2026, 11, 29, 1, 0, tzinfo=UTC), rng=FixedRandom())
    assert scheduled == datetime(2026, 11, 29, 2, 10, 1, tzinfo=UTC)
    assert site_today(site, datetime(2026, 11, 29, 1, 0)) == "2026-11-29"


async def test_unverified_day_is_suppressed_after_restart(env):
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.UNVERIFIED, "needs attention"))
    scheduler = scheduler_for(env, provider)
    assert len(await tick_and_wait(scheduler)) == 1
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        # Simulate an old scheduler's bad due value: history still prevents rerun.
        account.next_run_at = env[2]() - timedelta(seconds=1)
        session.add(account)
        session.commit()
    restarted = scheduler_for(env, provider)
    assert await tick_and_wait(restarted) == []
    provider.assert_awaited_once()
    env[4][0] += timedelta(days=1)
    assert len(await tick_and_wait(restarted)) == 1
    assert provider.await_count == 2


async def test_failed_retries_are_delayed_and_third_failure_holds(env):
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.FAILED, "temporary"))
    scheduler = scheduler_for(env, provider)
    assert len(await tick_and_wait(scheduler)) == 1
    assert await tick_and_wait(scheduler) == []
    env[4][0] += timedelta(minutes=5)
    assert len(await tick_and_wait(scheduler)) == 1
    assert await tick_and_wait(scheduler) == []
    env[4][0] += timedelta(minutes=15)
    assert len(await tick_and_wait(scheduler)) == 1
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        assert account.manual_hold and account.consecutive_failures == 3
    env[4][0] += timedelta(hours=1)
    assert await tick_and_wait(scheduler) == []
    assert provider.await_count == 3


async def test_failed_write_timeout_is_never_retried_same_day(env):
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.FAILED, "timeout", extra={"write_timeout": True}))
    scheduler = scheduler_for(env, provider)
    assert len(await tick_and_wait(scheduler)) == 1
    env[4][0] += timedelta(hours=1)
    assert await tick_and_wait(scheduler) == []
    provider.assert_awaited_once()


async def test_disabled_accounts_sites_and_manual_holds_are_skipped(env):
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        account.manual_hold = True
        session.add(account)
        session.commit()
    assert await tick_and_wait(scheduler_for(env)) == []
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        account.manual_hold = False
        account.enabled = False
        session.add(account)
        session.commit()
    assert await tick_and_wait(scheduler_for(env)) == []
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        account.enabled = True
        site = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
        site.enabled = False
        session.add(account)
        session.add(site)
        session.commit()
    assert await tick_and_wait(scheduler_for(env)) == []


@pytest.mark.parametrize("day", ["2026-11-29", None, ""])
async def test_earlier_timeout_blocks_later_manual_failure_for_site_day(env, day):
    factory, _, clock, identifier, _ = env
    now = clock()
    with factory() as session:
        account = session.get(AccountModel, identifier)
        account.next_run_at = now - timedelta(minutes=1)
        account.last_status, account.last_run_at = "failed", now - timedelta(minutes=10)
        for minutes in (20, 10):
            session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="failed",
                                    business_date=day, started_at=now - timedelta(minutes=minutes),
                                    evidence={"write_timeout": minutes == 20}))
        session.commit()
    provider = AsyncMock()
    assert await tick_and_wait(scheduler_for(env, provider)) == []
    provider.assert_not_awaited()
    with factory() as session:
        account = session.get(AccountModel, identifier)
        assert as_utc(account.next_run_at) == datetime(2026, 11, 29, 17, tzinfo=UTC)


async def test_scheduling_ignores_previous_day_and_other_site_history(env):
    factory, _, clock, identifier, _ = env
    with factory() as session:
        for key, day in (("agentrouter", "2026-11-28"), ("anyrouter", "2026-11-29")):
            session.add(RunLogModel(account_id=identifier, site_key=key, status="unverified",
                                    business_date=day, started_at=clock()))
        session.commit()
    assert len(await tick_and_wait(scheduler_for(env))) == 1


async def test_live_manual_job_is_not_in_the_scheduler_plan(env):
    entered, release = asyncio.Event(), asyncio.Event()

    async def manual(*args, **kwargs):
        entered.set()
        await release.wait()
        return CheckinOutcome(CheckinStatus.UNVERIFIED, "needs review")

    scheduler = scheduler_for(env, manual)
    active = asyncio.create_task(scheduler.runner.execute(env[3], "manual"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert await tick_and_wait(scheduler) == []
    finally:
        release.set()
        await active
    assert await tick_and_wait(scheduler) == []


async def test_stop_collects_worker_without_dispatching_its_plan(env, monkeypatch):
    import threading

    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    release, finished = threading.Event(), threading.Event()
    provider = AsyncMock()
    scheduler = scheduler_for(env, provider)

    def plan(inflight):
        loop.call_soon_threadsafe(entered.set)
        release.wait(timeout=5)
        finished.set()
        return [(env[3], "cron")]

    monkeypatch.setattr(scheduler, "_plan", plan)
    await scheduler.start()
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        stopping = asyncio.create_task(scheduler.stop())
        await asyncio.wait_for(scheduler._stop.wait(), timeout=3)
        assert not stopping.done()
    finally:
        release.set()
    await asyncio.wait_for(stopping, timeout=3)
    assert finished.is_set() and not scheduler.running
    provider.assert_not_awaited()


async def test_start_stop_idempotent_and_reschedule_persists(env):
    scheduler = scheduler_for(env)
    scheduled = scheduler.reschedule_account(env[3])
    assert scheduled > env[2]()
    with env[0]() as session:
        assert as_utc(session.get(AccountModel, env[3]).next_run_at) == scheduled
        account = session.get(AccountModel, env[3])
        account.enabled = False
        session.add(account)
        session.commit()
    await scheduler.start()
    task = scheduler._task
    await scheduler.start()
    assert scheduler.running and scheduler._task is task
    await scheduler.stop()
    await scheduler.stop()
    assert not scheduler.running
