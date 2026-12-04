"""Runner reward accounting: late evidence, daily scope and atomic increments."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from checkin_app.core.runner import CheckinRunner
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, VerificationEvidence


DAY = "2026-12-02"
NEXT_DAY = "2026-12-03"
NOW = datetime(2026, 12, 2, 4, tzinfo=UTC)


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "rewards.db"))
    box = SecretBox(tmp_path / "rewards.key")
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [NOW]
    with factory() as session:
        accounts = [AccountModel(name=name, site_key="agentrouter", jitter_seconds=0,
                                 secret_cipher=box.encrypt({"auth_type": "session"}))
                    for name in ("first", "second")]
        session.add_all(accounts)
        session.commit()
        identifiers = [account.id for account in accounts]
    yield factory, box, now, identifiers
    engine.dispose()


def outcome(amount, day=DAY, status=CheckinStatus.ALREADY):
    return CheckinOutcome(status, "offline ledger evidence", verification=VerificationEvidence(
        log_confirmed_today=True, reward_confirmed=amount, business_date=day,
        date_source="ledger_created_at"))


def runner(env, result):
    provider = AsyncMock(return_value=result)
    return CheckinRunner(env[0], env[1], clock=lambda: env[2][0], run_checkin_fn=provider,
                         site_interval=(0, 0)), provider


async def record(env, amount, *, day=DAY, status=CheckinStatus.ALREADY, identifier=None):
    task, _ = runner(env, outcome(amount, day, status))
    return await task.execute(identifier or env[3][0], "manual")


def records(env):
    with env[0]() as session:
        logs = session.exec(select(RunLogModel).order_by(RunLogModel.id)).all()
        notices = session.exec(select(NotificationOutboxModel).order_by(NotificationOutboxModel.id)).all()
    return logs, notices


async def test_unknown_success_keeps_cron_suppressed_but_late_manual_evidence_books_once(env):
    first = await record(env, None, status=CheckinStatus.SUCCESS)
    task, provider = runner(env, outcome(25))
    for trigger in ("cron", "catchup"):
        assert await task.execute(env[3][0], trigger) == "already_checked_in"
    provider.assert_not_awaited()
    with env[0]() as session:
        assert session.get(AccountModel, env[3][0]).last_success_date == DAY
    confirmed = await record(env, 25)
    duplicate = await record(env, 25)
    logs, notices = records(env)
    assert [log.reward for log in logs] == [0, 25, 0]
    assert [log.evidence["reward_confirmed"] for log in logs] == [None, 25, 25]
    assert [notice.payload["reward"] for notice in notices] == [0, 25, 0]
    assert [notice.payload["reward_known"] for notice in notices] == [False, True, True]
    assert [result.extra["run_id"] for result in (first, confirmed, duplicate)] == [log.id for log in logs]
    assert confirmed.verification.reward_confirmed == duplicate.verification.reward_confirmed == 25


async def test_higher_daily_confirmation_books_only_uncredited_increment(env):
    amounts = [10, 25, 25, 12, 0, None, 30]
    for amount in amounts:
        await record(env, amount)
    logs, notices = records(env)
    expected = [10, 15, 0, 0, 0, 0, 5]
    assert [log.reward for log in logs] == expected
    assert [notice.payload["reward"] for notice in notices] == expected
    assert sum(log.reward for log in logs) == 30
    assert [log.evidence["reward_confirmed"] for log in logs] == amounts


@pytest.mark.parametrize("first_amount", [None, 25])
async def test_old_business_day_is_independent_after_newer_success(env, first_amount):
    await record(env, first_amount)
    env[2][0] += timedelta(days=1)
    await record(env, 25, day=NEXT_DAY)
    await record(env, 25, day=DAY)
    await record(env, 25, day=DAY)
    logs, notices = records(env)
    assert [log.reward for log in logs] == ([0, 25, 25, 0] if first_amount is None else [25, 25, 0, 0])
    assert [log.business_date for log in logs] == [DAY, NEXT_DAY, DAY, DAY]
    assert [notice.payload["business_date"] for notice in notices] == [DAY, NEXT_DAY, DAY, DAY]
    with env[0]() as session:
        assert session.get(AccountModel, env[3][0]).last_success_date == NEXT_DAY


async def test_same_account_switching_sites_does_not_share_reward_credit(env):
    async def at_site(key, amount):
        with env[0]() as session:
            account = session.get(AccountModel, env[3][0])
            site = session.exec(select(SiteModel).where(SiteModel.key == key)).one()
            account.site_id, account.site_key = site.id, key
            session.add(account)
            session.commit()
        await record(env, amount)

    await at_site("agentrouter", 25)
    await at_site("anyrouter", 15)
    await at_site("anyrouter", 15)
    await at_site("agentrouter", 25)
    logs, _ = records(env)
    assert [log.site_key for log in logs] == ["agentrouter", "anyrouter", "anyrouter", "agentrouter"]
    assert [log.reward for log in logs] == [25, 15, 0, 0]


async def test_other_account_rewards_never_suppress_first_confirmation(env):
    for identifier in env[3]:
        await record(env, 25, identifier=identifier)
    await record(env, 25, identifier=env[3][1])
    logs, _ = records(env)
    assert [log.reward for log in logs] == [25, 25, 0]


@pytest.mark.parametrize("amount", [None, -1, -0.01, float("nan"), float("inf"), float("-inf"),
                                     True, False, "25", "invalid", "", [], {}, 10 ** 400],
                         ids=["missing", "negative-int", "negative-float", "nan", "inf", "negative-inf",
                              "true", "false", "numeric-string", "text", "empty", "list", "dict", "overflow"])
async def test_invalid_rewards_remain_unknown_and_allow_later_confirmation(env, amount):
    result = await record(env, amount, status=CheckinStatus.SUCCESS)
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.reward_confirmed is None
    await record(env, 25)
    logs, notices = records(env)
    assert [log.reward for log in logs] == [0, 25]
    assert logs[0].evidence["reward_confirmed"] is None
    assert notices[0].payload["reward_known"] is False
    assert notices[0].payload["evidence"]["reward_confirmed"] is None
    assert notices[1].payload["reward_known"] is True
    with env[0]() as session:
        account = session.get(AccountModel, env[3][0])
        assert account.last_success_date == DAY
        assert account.manual_hold is False


async def test_confirmed_zero_is_known_without_blocking_later_positive_amount(env):
    await record(env, 0)
    await record(env, 2.5)
    logs, notices = records(env)
    assert [log.reward for log in logs] == [0, 2.5]
    assert [notice.payload["reward_known"] for notice in notices] == [True, True]


@pytest.mark.parametrize("status", [CheckinStatus.UNVERIFIED, CheckinStatus.FAILED])
async def test_unsuccessful_outcome_does_not_credit_reward_evidence(env, status):
    await record(env, 25, status=status)
    await record(env, 25)
    logs, notices = records(env)
    assert [log.reward for log in logs] == [0, 25]
    assert [notice.payload["reward"] for notice in notices] == [0, 25]


async def test_fractional_corrections_remain_deduplicated(env):
    for amount in [0.1, 0.3, 0.6, 0.6, 0.8, 0.8]:
        await record(env, amount)
    logs, _ = records(env)
    assert [log.reward for log in logs] == pytest.approx([0.1, 0.2, 0.3, 0, 0.2, 0])
    assert logs[3].reward == logs[5].reward == 0
    assert sum(log.reward for log in logs) == pytest.approx(0.8)


async def test_existing_credited_amount_wins_over_success_date_or_raw_evidence(env):
    with env[0]() as session:
        session.add_all([
            RunLogModel(account_id=env[3][0], site_key="agentrouter", status="success",
                        business_date=DAY, reward=10, evidence={}),
            RunLogModel(account_id=env[3][0], site_key="agentrouter", status="already",
                        business_date=DAY, reward=5, evidence={"reward_confirmed": 15}),
        ])
        # Legacy or repaired records can exist without the scheduler marker.
        assert session.get(AccountModel, env[3][0]).last_success_date is None
        session.commit()
    await record(env, 25)
    await record(env, 25)
    logs, notices = records(env)
    assert [log.reward for log in logs] == [10, 5, 10, 0]
    assert [notice.payload["reward"] for notice in notices] == [10, 0]


async def test_oversized_historical_credit_sum_cannot_fail_or_add_credit(env):
    with env[0]() as session:
        session.add_all([
            RunLogModel(account_id=env[3][0], site_key="agentrouter", status="success",
                        business_date=DAY, reward=1e308)
            for _ in range(2)
        ])
        session.commit()
    await record(env, 1e308)
    logs, notices = records(env)
    assert logs[-1].reward == notices[-1].payload["reward"] == 0
    assert notices[-1].payload["reward_known"] is True


async def test_failed_late_confirmation_transaction_does_not_consume_credit(env):
    await record(env, None, status=CheckinStatus.SUCCESS)
    task, provider = runner(env, outcome(25))
    identifier, token = env[3][0], "late-confirmation-claim"
    assert task._claim(identifier, token)
    with env[0]() as session:
        account = session.get(AccountModel, identifier)
        version = account.credential_version
        spec = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one().to_spec()

    def fail_outbox(*args):
        raise RuntimeError("injected outbox failure")

    event.listen(NotificationOutboxModel, "before_insert", fail_outbox)
    try:
        with pytest.raises(RuntimeError, match="injected outbox failure"):
            task._persist(identifier, token, "manual", spec, NOW, outcome(25), None, None,
                          credential_version=version)
    finally:
        event.remove(NotificationOutboxModel, "before_insert", fail_outbox)
    logs, notices = records(env)
    assert [log.reward for log in logs] == [0]
    assert len(notices) == 1
    payload, _ = task._persist(identifier, token, "manual", spec, NOW, outcome(25), None, None,
                               credential_version=version)
    provider.assert_not_awaited()
    assert payload["reward"] == 25
    logs, notices = records(env)
    assert [log.reward for log in logs] == [0, 25]
    assert [notice.payload["reward"] for notice in notices] == [0, 25]
