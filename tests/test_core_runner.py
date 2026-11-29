"""D-01/D-03/D-06/D-08/D-10/D-12: offline execution and transaction regressions."""

import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from checkin_app.core.events import AsyncEventBus
from checkin_app.core.runner import CheckinRunner, ExecutionPersistenceError
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, HttpTrace, SessionState, VerificationEvidence


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "runner.db"))
    box = SecretBox(tmp_path / "runner.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    clock = lambda: datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
    raw = {"auth_type": "password", "username": "mail@example.test", "password": "private-passphrase", "cookies": {"session": "old-cookie"}, "cookie_attributes": {"session": {"domain": "ps.air-outer.com", "path": "/"}}}
    with factory() as session:
        account = AccountModel(name="demo", site_key="agentrouter", auth_type="password", secret_cipher=box.encrypt(raw), jitter_seconds=0)
        session.add(account)
        session.commit()
        account_id = account.id
    yield factory, box, clock, account_id, raw
    engine.dispose()


def runner_for(env, outcome=None, **options):
    factory, box, clock, _, _ = env
    provider = options.pop("run_checkin_fn", AsyncMock(return_value=outcome or CheckinOutcome(CheckinStatus.SUCCESS, "ok")))
    return CheckinRunner(factory, box, clock=clock, run_checkin_fn=provider, site_interval=(0, 0), **options)


async def test_claim_conflict_never_queues_and_both_runner_instances_share_claim(env):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []
    async def provider(*args, **kwargs):
        calls.append(1)
        entered.set()
        await release.wait()
        return CheckinOutcome(CheckinStatus.SUCCESS, "done")
    first = runner_for(env, run_checkin_fn=provider)
    second = runner_for(env, run_checkin_fn=provider)
    pending = asyncio.create_task(first.execute(env[3], "manual"))
    await entered.wait()
    assert await asyncio.wait_for(second.execute(env[3], "bot"), timeout=0.2) == "already_running"
    release.set()
    assert (await pending).status == CheckinStatus.SUCCESS
    assert calls == [1]
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        assert account.claim_token is account.claimed_at is account.running_until is None
        assert len(session.exec(select(RunLogModel)).all()) == 1
        assert len(session.exec(select(NotificationOutboxModel)).all()) == 1


async def test_claim_expiration_recovers_and_old_owner_cannot_release_new_claim(env):
    factory, _, clock, account_id, _ = env
    with factory() as session:
        account = session.get(AccountModel, account_id)
        account.execution_phase = "claimed"
        account.claim_token = "stale"
        account.claimed_at = clock() - timedelta(hours=1)
        account.running_until = clock() - timedelta(seconds=1)
        session.add(account)
        session.commit()
    runner = runner_for(env)
    assert (await runner.execute(account_id)).status.is_ok
    assert runner._claim(account_id, "new-owner")
    runner._release(account_id, "stale")
    with factory() as session:
        assert session.get(AccountModel, account_id).claim_token == "new-owner"
    runner._release(account_id, "new-owner")


async def test_d8_run_and_outbox_commit_once_then_publish(env):
    factory, _, _, account_id, _ = env
    bus = AsyncEventBus()
    subscription = bus.subscribe()
    runner = runner_for(env, event_bus=bus)
    assert (await runner.execute(account_id)).status.is_ok
    events = [await subscription.get() for _ in range(3)]
    assert [item.type for item in events] == ["checkin_started", "checkin_finished", "account_status_changed"]
    with factory() as session:
        run = session.exec(select(RunLogModel)).one()
        outbox = session.exec(select(NotificationOutboxModel)).one()
        assert outbox.run_id == run.id
        assert outbox.status == "pending"
        assert outbox.payload["run_id"] == run.id
        assert outbox.payload["masked_message"] == "ok"
        assert outbox.payload["needs_relogin"] is False
        assert events[1].payload["run_id"] == run.id
    subscription.close()


async def test_d8_rollback_outbox_insert_leaves_no_run_or_finish_event(env):
    factory, _, _, account_id, _ = env
    seen_run_before_outbox = []
    def fail_outbox(mapper, connection, target):
        seen_run_before_outbox.append(connection.execute(select(RunLogModel.id)).first() is not None)
        raise RuntimeError("injected persistence failure")
    event.listen(NotificationOutboxModel, "before_insert", fail_outbox)
    bus = AsyncEventBus()
    subscription = bus.subscribe()
    try:
        with pytest.raises(ExecutionPersistenceError, match="Unable to persist"):
            await runner_for(env, event_bus=bus).execute(account_id)
    finally:
        event.remove(NotificationOutboxModel, "before_insert", fail_outbox)
    assert seen_run_before_outbox == [True]
    assert (await subscription.get()).type == "checkin_started"
    assert subscription.queue.empty()
    with factory() as session:
        assert session.exec(select(RunLogModel)).all() == []
        assert session.exec(select(NotificationOutboxModel)).all() == []
        assert session.get(AccountModel, account_id).manual_hold
    subscription.close()


@pytest.mark.parametrize("verified", [False, True])
async def test_session_rolls_only_when_verified_and_preserves_scope(env, verified):
    factory, box, _, account_id, raw = env
    saved = SessionState(cookies=raw["cookies"], cookie_attributes=raw["cookie_attributes"], api_user="42", verified=True)
    raw["session"] = asdict(saved)
    with factory() as session:
        account = session.get(AccountModel, account_id)
        account.secret_cipher = box.encrypt(raw)
        original_cipher = account.secret_cipher
        session.add(account)
        session.commit()
    replacement = SessionState(cookies={"session": "fresh-cookie"}, cookie_attributes={"session": {"domain": "ps.air-outer.com", "path": "/", "secure": True}}, verified=verified, api_user="43", session_created_at=1234)
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "done", updated_session=replacement))
    result = await runner_for(env, run_checkin_fn=provider).execute(account_id)
    assert result.updated_session is None
    assert provider.await_args.kwargs["session"] == saved
    with factory() as session:
        account = session.get(AccountModel, account_id)
        decoded = box.decrypt(account.secret_cipher)
        if verified:
            assert decoded["cookies"] == replacement.cookies
            assert decoded["cookie_attributes"] == replacement.cookie_attributes
            assert decoded["session"] == asdict(replacement)
            assert account.session_created_at == 1234
        else:
            assert account.secret_cipher == original_cipher
            assert decoded == raw


async def test_unverified_saved_session_is_not_restored(env):
    factory, box, _, account_id, raw = env
    raw["session"] = {"cookies": {"session": "untrusted"}, "verified": False}
    with factory() as session:
        account = session.get(AccountModel, account_id)
        account.secret_cipher = box.encrypt(raw)
        session.add(account)
        session.commit()
    provider = AsyncMock(return_value=CheckinOutcome(CheckinStatus.UNVERIFIED, "pending"))
    await runner_for(env, run_checkin_fn=provider).execute(account_id)
    assert provider.await_args.kwargs["session"] is None


async def test_manual_required_holds_and_requests_relogin(env):
    result = await runner_for(env, CheckinOutcome(CheckinStatus.MANUAL_REQUIRED, "update credentials")).execute(env[3])
    assert result.status == CheckinStatus.MANUAL_REQUIRED
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        assert account.manual_hold
        assert account.consecutive_failures == 0
        payload = session.exec(select(NotificationOutboxModel)).one().payload
        assert payload["needs_attention"] and payload["needs_relogin"]


async def test_failed_circuit_breaker_and_success_resets_count(env):
    runner = runner_for(env, CheckinOutcome(CheckinStatus.FAILED, "temporary"))
    for count in (1, 2, 3):
        assert (await runner.execute(env[3])).status == CheckinStatus.FAILED
        with env[0]() as session:
            account = session.get(AccountModel, env[3])
            assert account.consecutive_failures == count
            assert account.manual_hold is (count == 3)
    assert await runner.execute(env[3]) == "manual_hold"
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        account.manual_hold = False
        session.add(account)
        session.commit()
    await runner_for(env).execute(env[3])
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        assert account.consecutive_failures == 0
        assert account.last_success_date == "2026-11-29"


async def test_unverified_no_success_or_failure_and_next_day(env):
    await runner_for(env, CheckinOutcome(CheckinStatus.UNVERIFIED, "attention", extra={"write_timeout": True})).execute(env[3])
    with env[0]() as session:
        account = session.get(AccountModel, env[3])
        assert account.last_success_date is None
        assert account.consecutive_failures == 0
        assert account.next_run_at.replace(tzinfo=UTC) == datetime(2026, 11, 29, 17, 0, tzinfo=UTC)
        assert session.exec(select(NotificationOutboxModel)).one().payload["needs_attention"]
        assert session.exec(select(RunLogModel)).one().evidence["write_timeout"]


async def test_sensitive_values_redacted_from_outcome_db_events_and_exceptions(env):
    factory, _, _, account_id, raw = env
    text = f"failed {raw['username']} private-passphrase old-cookie fresh-cookie"
    outcome = CheckinOutcome(CheckinStatus.UNVERIFIED, text, updated_session=SessionState(cookies={"session": "fresh-cookie"}, verified=True), traces=[HttpTrace("GET", "https://agent.test?token=old-cookie", 200, 1, snippet=text)], extra={"debug": text, "access_token": "private-token"})
    bus = AsyncEventBus()
    subscription = bus.subscribe()
    result = await runner_for(env, outcome, event_bus=bus).execute(account_id)
    with factory() as session:
        run = session.exec(select(RunLogModel)).one()
        payload = session.exec(select(NotificationOutboxModel)).one().payload
        serialized = json.dumps({"message": result.message, "extra": result.extra, "run": run.model_dump(mode="json"), "payload": payload, "events": [(await subscription.get()).to_dict() for _ in range(3)]})
    for secret in (raw["username"], "private-passphrase", "old-cookie", "fresh-cookie", "private-token"):
        assert secret not in serialized
    subscription.close()
    async def broken(*args, **kwargs):
        raise RuntimeError("private-passphrase old-cookie")
    # Provider exception text is never copied into a result or traceback.
    result = await runner_for(env, run_checkin_fn=broken).execute(account_id)
    assert result.status == CheckinStatus.UNVERIFIED
    assert "private-passphrase" not in result.message


async def test_same_site_serial_other_sites_concurrent_global_limit_three(env):
    factory, box, _, account_id, raw = env
    ids = [account_id]
    with factory() as session:
        site = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
        same = AccountModel(name="same-site", site_id=site.id, secret_cipher=box.encrypt(raw), jitter_seconds=0)
        session.add(same)
        session.flush()
        ids.append(same.id)
        for number in range(4):
            custom = SiteModel(key=f"custom{number}", name="other", kind="newapi", base_url=f"https://other{number}.test")
            session.add(custom)
            session.flush()
            account = AccountModel(name="other", site_id=custom.id, secret_cipher=box.encrypt(raw), jitter_seconds=0)
            session.add(account)
            session.flush()
            ids.append(account.id)
        session.commit()
    live = 0
    maximum = 0
    sites = set()
    entered = asyncio.Event()
    release = asyncio.Event()
    async def provider(site, creds, **kwargs):
        nonlocal live, maximum
        assert site.key not in sites
        sites.add(site.key)
        live += 1
        maximum = max(maximum, live)
        if live == 3:
            entered.set()
        await release.wait()
        live -= 1
        sites.remove(site.key)
        return CheckinOutcome(CheckinStatus.SUCCESS, "ok")
    runner = runner_for(env, run_checkin_fn=provider)
    tasks = [asyncio.create_task(runner.execute(identifier)) for identifier in ids]
    await entered.wait()
    assert maximum == 3
    release.set()
    results = await asyncio.gather(*tasks)
    assert all(result.status.is_ok for result in results)
    assert maximum == 3


async def test_random_same_site_gap_is_injectable(env):
    factory, box, _, _, raw = env
    with factory() as session:
        other = AccountModel(name="second", site_key="agentrouter", secret_cipher=box.encrypt(raw), jitter_seconds=0)
        session.add(other)
        session.commit()
        other_id = other.id
    sleep = AsyncMock()
    runner = CheckinRunner(factory, box, clock=env[2], sleep=sleep, site_interval=(15, 15), run_checkin_fn=AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "ok")))
    await runner.execute(env[3])
    await runner.execute(other_id)
    assert sleep.await_count == 1
    assert 14 < sleep.await_args.args[0] <= 15


async def test_bounded_events_filter_drop_and_shutdown():
    bus = AsyncEventBus(max_queue_size=1)
    slow = bus.subscribe("checkin_finished")
    fast = bus.subscribe("account_status_changed")
    await bus.publish("checkin_started", {"id": 0})
    await bus.publish("checkin_finished", {"id": 1})
    await bus.publish("checkin_finished", {"id": 2})
    assert slow.dropped == 1
    assert (await slow.get()).payload == {"id": 2}
    assert fast.queue.empty()
    blocked = asyncio.create_task(slow.get())
    await bus.close()
    with pytest.raises(StopAsyncIteration):
        await blocked
    assert bus.subscriber_count == 0
