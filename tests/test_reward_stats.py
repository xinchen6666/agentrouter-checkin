"""Reward evidence counts are independent of attempt count and latest status."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader
from sqlmodel import Session

from checkin_app.bot.commands import BotAdminGate, CommandRouter
from checkin_app.core.services import AccountService, CheckinService, SiteService, _run_summary
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import BotBindingModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
import checkin_app.web as web_package


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "rewards.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    now = datetime(2026, 12, 2, 4, tzinfo=UTC)
    box = SecretBox(tmp_path / "rewards.key")
    accounts = AccountService(factory, box, clock=lambda: now)
    checkins = CheckinService(factory, object(), clock=lambda: now)
    with factory() as session:
        session.add(BotBindingModel(platform="telegram", user_id="reader", chat_id="chat"))
        session.commit()
    router = CommandRouter(accounts, checkins, SiteService(factory, box), BotAdminGate(factory))
    yield SimpleNamespace(factory=factory, accounts=accounts, checkins=checkins, router=router, now=now)
    engine.dispose()


def add_account(env, name, site="agentrouter"):
    return env.accounts.create_account(name=name, site_key=site, credentials={"auth_type": "session"})["id"]


def save(env, *runs):
    with env.factory() as session:
        session.add_all(runs)
        session.commit()


def run(env, account, *, reward=0, confirmed=None, status="already", day="2026-12-02", offset=0, site="agentrouter", **fields):
    return RunLogModel(account_id=account, site_key=site, status=status, reward=reward,
                       evidence={"reward_confirmed": confirmed}, business_date=day,
                       started_at=env.now + timedelta(seconds=offset), **fields)


def render_stats(stats):
    templates = Path(web_package.__file__).resolve().parent / "templates"
    html = Environment(loader=FileSystemLoader(templates), autoescape=True).get_template("_stats.html").render(stats=stats)
    # Formatting may insert whitespace between tags; reward text/amounts and
    # every business assertion below remain exact, including zero vs unknown.
    return re.sub(r">\s+<", "><", html)


async def bot_stats(env):
    return await env.router.handle("telegram", "reader", "chat", "统计", None)


def assert_reward_counts(stats, amount, known, unknown, *, total=None):
    assert stats["reward"] == amount
    assert (stats["reward_known"], stats["reward_unknown"]) == (known, unknown)
    total = total or (amount, known, unknown)
    assert (stats["total_reward"], stats["total_reward_known"], stats["total_reward_unknown"]) == total


async def test_ten_unknown_already_logs_count_account_days_without_guessing_reward(env):
    first, second = [add_account(env, name) for name in ("first", "second")]
    for account in (first, second):
        save(env, *(run(env, account, day=day, offset=i,
                       balance_before={"quota": 100}, balance_after={"quota": 125}, balance_delta=25)
                    for i, day in enumerate(["2026-11-30", "2026-11-30", "2026-12-01", "2026-12-01", "2026-12-02"])))
    stats = env.checkins.get_stats()
    assert_reward_counts(stats, 0, 0, 2, total=(0, 0, 6))
    assert_reward_counts(stats["sites"]["agentrouter"], 0, 0, 2, total=(0, 0, 6))
    assert stats["success"] == 2 and stats["run_count"] == 2
    assert all(row["reward_known"] is False for row in env.checkins.get_run_history(first))
    html, reply = render_stats(stats), await bot_stats(env)
    assert "今日确认奖励</span><strong class=\"reward-value is-strong\">金额未确认" in html
    assert "累计确认奖励</span><strong class=\"reward-value\">金额未确认" in html
    assert "今日确认奖励：金额未确认（2 个账号日）" in reply
    assert "累计确认奖励：金额未确认（6 个账号日）" in reply
    assert "AgentRouter（2026-12-02，Asia/Shanghai）：今日 金额未确认（2 个账号日）；累计 金额未确认（6 个账号日）" in reply
    assert "$0.00" not in html + reply and "$25.00" not in html + reply


async def test_mixed_confirmations_resolve_unknowns_and_survive_later_failure(env):
    paid, zero, unknown, failed = [add_account(env, str(i)) for i in range(4)]
    save(env,
         run(env, paid, day="2026-12-01"),
         run(env, paid), run(env, paid, reward=25, confirmed=25, offset=1),
         run(env, paid, reward=0, confirmed=25, offset=2), run(env, paid, status="failed", offset=3),
         run(env, zero), run(env, zero, confirmed=0, offset=1),
         run(env, unknown), run(env, unknown, offset=1), run(env, failed, status="failed"))
    stats = env.checkins.get_stats()
    assert_reward_counts(stats, 25, 2, 2, total=(25, 2, 3))
    assert_reward_counts(stats["sites"]["agentrouter"], 25, 2, 2, total=(25, 2, 3))
    assert stats["success"] == 2 and stats["failed"] == 2
    assert stats["run_count"] == 9 and stats["run_counts"]["failed"] == 2
    html, reply = render_stats(stats), await bot_stats(env)
    assert "今日确认奖励</span><strong class=\"reward-value is-strong\">$25.00<small>另有 2 个账号日金额未确认" in html
    assert "累计确认奖励</span><strong class=\"reward-value\">$25.00<small>另有 3 个账号日金额未确认" in html
    assert "今日确认奖励：$25.00（另有 2 个账号日金额未确认）" in reply
    assert "累计确认奖励：$25.00（另有 3 个账号日金额未确认）" in reply
    assert "今日 $25.00（另有 2 个账号日金额未确认）；累计 $25.00（另有 3 个账号日金额未确认）" in reply


@pytest.mark.parametrize("confirmed,reward", [(0, 0), (25, 25)])
async def test_explicit_zero_and_positive_amounts_are_both_known(env, confirmed, reward):
    identifier = add_account(env, "known")
    save(env, run(env, identifier, confirmed=confirmed, reward=reward))
    stats = env.checkins.get_stats()
    assert_reward_counts(stats, reward, 1, 0)
    assert env.checkins.get_run_history(identifier)[0]["reward_known"] is True
    rendered = f"${reward:.2f}"
    html, reply = render_stats(stats), await bot_stats(env)
    assert f"今日确认奖励</span><strong class=\"reward-value is-strong\">{rendered}</strong>" in html
    assert f"累计确认奖励</span><strong class=\"reward-value\">{rendered}</strong>" in html
    assert f"今日确认奖励：{rendered}" in reply
    assert f"累计确认奖励：{rendered}" in reply


async def test_no_record_has_no_unknown_or_confirmed_account_days(env):
    add_account(env, "not-run")
    stats = env.checkins.get_stats()
    assert_reward_counts(stats, 0, 0, 0)
    assert stats["not_run"] == 1
    assert "今日确认奖励</span><strong class=\"reward-value is-strong\">暂无记录</strong>" in render_stats(stats)
    assert "今日确认奖励：暂无记录" in await bot_stats(env)


def test_trend_boundaries_late_credit_missing_unknown_and_known_zero(env):
    paid, unknown = (add_account(env, name) for name in ("confirmed", "unconfirmed"))
    def dated(offset, reward):
        return run(env, paid, day=(env.now - timedelta(days=offset)).date().isoformat(),
                   confirmed=reward, reward=reward)

    save(env, dated(30, 100), dated(29, 3), dated(7, 7), dated(6, 6), dated(3, 0), dated(-1, 500),
         run(env, paid, day="2026-12-01"), run(env, unknown, day="2026-12-01"),
         run(env, paid), dated(0, 2), run(env, paid, confirmed=2, reward=0, offset=1),
         run(env, paid, confirmed=5, reward=3, offset=2), run(env, unknown))
    stats = env.checkins.get_stats()
    trend = stats["reward_trend"]
    assert [p["days_ago"] for p in trend] == list(range(29, -1, -1))
    assert [p["date"] for p in trend] == [(env.now - timedelta(days=i)).date().isoformat() for i in range(29, -1, -1)]
    assert sum(p["reward"] for p in trend) == 21 and stats["total_reward"] == 621
    assert sum(p["reward"] for p in trend[-7:]) == 11
    assert [(p["reward"], p["reward_known"], p["reward_unknown"]) for p in trend[-4:]] == [
        (0, 1, 0), (0, 0, 0), (0, 0, 2), (5, 1, 1)]
    html = render_stats(stats)
    assert "2026-11-29 · $0.00" in html and "2026-11-30 · 无记录" in html
    assert "2026-12-01 · 2 个账号日未确认" in html
    assert "2026-12-02 · $5.00，另有 1 个账号日未确认" in html
    assert '$11.00</strong>' in html and '$21.00</strong>' in html


def test_runner_increments_sum_once_without_recounting_repeated_evidence(env):
    identifier = add_account(env, "increment")
    save(env, run(env, identifier),
         run(env, identifier, confirmed=0, offset=1),
         run(env, identifier, confirmed=25, reward=25, offset=2),
         run(env, identifier, confirmed=25, reward=0, offset=3),
         run(env, identifier, confirmed=30, reward=5, offset=4),
         run(env, identifier, status="unverified", offset=5))
    stats = env.checkins.get_stats()
    assert_reward_counts(stats, 30, 1, 0)
    assert stats["unverified"] == 1 and stats["run_count"] == 6


def test_account_site_and_business_day_are_independent_keys(env):
    first, second = [add_account(env, name) for name in ("first", "second")]
    save(env,
         run(env, first, confirmed=25, reward=25),
         run(env, first, day="2026-12-01"),
         run(env, second),
         run(env, first, site="anyrouter"),
         run(env, first, site="anyrouter", confirmed=5, reward=5, offset=1))
    stats = env.checkins.get_stats()
    assert_reward_counts(stats, 30, 2, 1, total=(30, 2, 2))
    assert_reward_counts(stats["sites"]["agentrouter"], 25, 1, 1, total=(25, 1, 2))
    assert_reward_counts(stats["sites"]["anyrouter"], 5, 1, 0)
    for field in ("reward", "reward_known", "reward_unknown", "total_reward", "total_reward_known", "total_reward_unknown"):
        assert stats[field] == sum(site[field] for site in stats["sites"].values())


def test_legacy_positive_persisted_amount_is_compatible_without_evidence(env):
    identifier = add_account(env, "legacy")
    positive = run(env, identifier, reward=12.5)
    positive.evidence = {}
    save(env, positive, run(env, identifier, offset=1))
    assert_reward_counts(env.checkins.get_stats(), 12.5, 1, 0)
    history = env.checkins.get_run_history(identifier)
    assert history[0]["reward_known"] is False
    assert history[1]["reward_known"] is True and history[1]["reward"] == 12.5


@pytest.mark.parametrize("evidence,reward,status,known", [
    ({}, 0, "already", False), ({}, 4, "success", True),
    ({"reward_confirmed": None}, 0, "already", False),
    ({"reward_confirmed": None}, 4, "success", False),
    ({"reward_confirmed": 0}, 0, "already", True),
    ({"reward_confirmed": 4}, 4, "success", True),
    ({"reward_confirmed": 4}, 0, "failed", False),
    ({"reward_confirmed": 4}, 0, "unverified", False),
    ({"reward_confirmed": True}, 0, "already", False),
    ({"reward_confirmed": "25"}, 0, "already", False),
    ({"reward_confirmed": -1}, 0, "already", False),
    ({"reward_confirmed": float("nan")}, 0, "already", False),
    ({"reward_confirmed": float("inf")}, 0, "already", False),
])
def test_run_summary_distinguishes_valid_zero_missing_and_invalid_evidence(evidence, reward, status, known):
    row = RunLogModel(account_id=1, site_key="agentrouter", status=status, reward=reward, evidence=evidence)
    summary = _run_summary(row)
    assert summary["reward_known"] is known
    assert summary["reward"] == reward
