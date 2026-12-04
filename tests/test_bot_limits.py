"""Offline regressions for bounded Bot replies and exact status/balance filters."""

from __future__ import annotations

import html
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlmodel import Session

from checkin_app.bot.commands import (
    BotAdminGate,
    CommandRouter,
    _MAX_REPLY_UNITS,
    _reply_units,
)
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import BotBindingModel
from checkin_app.infra.secrets import SecretBox


def _telegram_utf16_units(text: str) -> int:
    return len(html.escape(text, quote=False).encode("utf-16-le")) // 2


@pytest.fixture
def bot_env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "bot-limits.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [datetime(2026, 11, 29, 4, tzinfo=UTC)]
    gate = BotAdminGate(factory, clock=lambda: now[0])
    with factory() as session:
        session.add(BotBindingModel(platform="feishu", user_id="admin", chat_id="chat", is_admin=True))
        session.add(BotBindingModel(platform="telegram", user_id="reader", chat_id="tg-chat", is_admin=False))
        session.add(BotBindingModel(platform="telegram", user_id="disabled", chat_id="tg-chat", enabled=False))
        session.commit()
    accounts = Mock()
    accounts.list_accounts.return_value = [
        {
            "id": 1, "name": "阿尔法主号", "enabled": True, "site_key": "agentrouter", "site_name": "AgentRouter",
            "timezone": "Asia/Shanghai", "next_run_at": now[0] + timedelta(hours=2),
            "latest_run": {"status": "success", "started_at": now[0], "balance_after": {"quota": 120.5}, "reward": 25.0},
        },
        {
            "id": 2, "name": "贝塔副号", "enabled": True, "site_key": "anyrouter", "site_name": "AnyRouter",
            "timezone": "UTC", "next_run_at": now[0] + timedelta(hours=3),
            "latest_run": {"status": "failed", "started_at": now[0], "balance_after": {"quota": 40.0}},
        },
        {
            "id": 3, "name": "伽马三号", "enabled": False, "site_key": "anyrouter", "site_name": "AnyRouter",
            "timezone": "UTC", "next_run_at": None,
            "latest_run": {},
        },
    ]
    checkin = SimpleNamespace(
        submit_batch=AsyncMock(),
        trigger_checkin=AsyncMock(),
        trigger_all=AsyncMock(),
        get_stats=Mock(return_value={
            "success": 1, "failed": 1, "unverified": 0, "manual_required": 0,
            "reward": 25.0, "reward_known": 1, "reward_unknown": 0,
            "total_reward": 100.0, "total_reward_known": 4, "total_reward_unknown": 0,
            "sites": {},
        }),
    )
    sites = SimpleNamespace(
        list_sites=Mock(return_value=[
            {"key": "agentrouter", "name": "AgentRouter"},
            {"key": "anyrouter", "name": "AnyRouter"},
            {"key": "empty-site", "name": "EmptySite"},
        ])
    )
    router = CommandRouter(accounts, checkin, sites, gate, clock=lambda: now[0])
    yield SimpleNamespace(factory=factory, gate=gate, accounts=accounts, checkin=checkin, sites=sites, router=router, now=now)
    engine.dispose()


def test_bounded_status_balance_stats_and_batch_stay_within_telegram_utf16_html_budget(bot_env):
    now = bot_env.now[0]
    many_accounts = [
        {
            "id": i,
            "name": f"账号<{i}>&🔥",
            "enabled": True,
            "site_key": "agentrouter",
            "timezone": "Asia/Shanghai",
            "next_run_at": now + timedelta(hours=1),
            "latest_run": {
                "status": "success" if i % 2 == 0 else "failed",
                "started_at": now,
                "balance_before": {"quota": 10.0},
                "balance_after": {"quota": 15.0},
                "balance_delta": 5.0,
                "usage": 0.0,
                "reward": 5.0 if i % 2 == 0 else 0.0,
                "reward_known": i % 2 == 0,
            },
        }
        for i in range(1, 201)
    ]

    status_text = bot_env.router._status(many_accounts)
    assert _telegram_utf16_units(status_text) <= _MAX_REPLY_UNITS < 4096
    assert "账号今日状态：" in status_text
    assert "另有" in status_text and "共 200 个账号" in status_text
    assert "成功 100" in status_text and "失败 100" in status_text

    balance_text = bot_env.router._balance(many_accounts)
    assert _telegram_utf16_units(balance_text) <= _MAX_REPLY_UNITS < 4096
    assert "余额汇总：" in balance_text
    assert "另有" in balance_text and "请到 Web 查看" in balance_text
    # Total must reflect all 200 accounts (200 * 15 = 3000.00), not just shown rows.
    assert "已知余额合计：3000.00（200/200 个账号）" in balance_text

    batch_results = [
        {
            "account_id": i,
            "status": "success",
            "reward": 2.5,
            "reward_known": True,
            "balance_before": {"quota": 10.0},
            "balance_after": {"quota": 12.5},
            "balance_delta": 2.5,
            "usage": 0.0,
        }
        for i in range(1, 201)
    ]
    batch_text = bot_env.router._batch_reply(batch_results, many_accounts)
    assert _telegram_utf16_units(batch_text) <= _MAX_REPLY_UNITS < 4096
    assert "成功 200" in batch_text
    assert "确认奖励合计：$500.00（已确认 200 个账号）" in batch_text
    assert "已知余额合计：$2500.00（200/200 个账号）" in batch_text
    assert "另有" in batch_text

    many_sites = {
        f"site-{i}": {
            "site_key": f"site-{i}",
            "site_name": f"Site&<{i}>🔥",
            "date": "2026-11-29",
            "timezone": "Asia/Shanghai",
            "reward": 1.0, "reward_known": 1, "reward_unknown": 0,
            "total_reward": 10.0, "total_reward_known": 10, "total_reward_unknown": 0,
        }
        for i in range(1, 151)
    }
    stats_text = bot_env.router._stats({
        "success": 150, "failed": 0, "unverified": 0, "manual_required": 0,
        "reward": 150.0, "reward_known": 150, "reward_unknown": 0,
        "total_reward": 1500.0, "total_reward_known": 1500, "total_reward_unknown": 0,
        "sites": many_sites,
    })
    assert _telegram_utf16_units(stats_text) <= _MAX_REPLY_UNITS < 4096
    assert "今日统计（账号最终状态）：成功 150" in stats_text
    assert "今日确认奖励：$150.00" in stats_text
    assert "累计确认奖励：$1500.00" in stats_text
    assert "另有" in stats_text and "共 150 个站点" in stats_text


def test_single_giant_names_and_html_utf16_expansion_stay_bounded(bot_env):
    now = bot_env.now[0]
    giant_html = "&<>" * 1500  # 4500 chars -> ~19500 chars after HTML escaping
    giant_emoji = "🔥𠀀" * 1500  # 3000 code points -> 6000 UTF-16 code units

    stats_text = bot_env.router._stats({
        "success": 2, "failed": 0, "unverified": 0, "manual_required": 0,
        "reward": 50.0, "reward_known": 2, "reward_unknown": 0,
        "total_reward": 200.0, "total_reward_known": 8, "total_reward_unknown": 0,
        "sites": {
            "s1": {
                "site_key": "s1", "site_name": giant_html, "date": "2026-11-29", "timezone": giant_emoji,
                "reward": 25.0, "reward_known": 1, "reward_unknown": 0,
                "total_reward": 100.0, "total_reward_known": 4, "total_reward_unknown": 0,
            },
            "s2": {
                "site_key": "s2", "site_name": giant_emoji, "date": "2026-11-29", "timezone": "UTC",
                "reward": 25.0, "reward_known": 1, "reward_unknown": 0,
                "total_reward": 100.0, "total_reward_known": 4, "total_reward_unknown": 0,
            },
        },
    })
    assert _telegram_utf16_units(stats_text) <= _MAX_REPLY_UNITS < 4096
    assert _reply_units(stats_text) == _telegram_utf16_units(stats_text)
    assert "今日确认奖励：$50.00" in stats_text
    assert "累计确认奖励：$200.00" in stats_text
    assert "今日 $25.00" in stats_text

    giant_accounts = [
        {
            "id": "9" * 1000,
            "name": giant_html,
            "enabled": True,
            "timezone": giant_html,
            "next_run_at": now,
            "latest_run": {"status": "success", "started_at": now, "balance_after": {"quota": 42.0}, "reward": 10.0},
        },
        {
            "id": 2,
            "name": giant_emoji,
            "enabled": True,
            "timezone": giant_emoji,
            "next_run_at": now,
            "latest_run": {"status": "success", "started_at": now, "balance_after": {"quota": 8.0}, "reward": 5.0},
        },
    ]
    status_text = bot_env.router._status(giant_accounts)
    balance_text = bot_env.router._balance(giant_accounts)
    batch_text = bot_env.router._batch_reply(
        [{"account_id": "9" * 1000, "status": "success", "reward": 10.0, "balance_after": {"quota": 42.0}}],
        giant_accounts,
    )
    for rendered in (status_text, balance_text, batch_text):
        assert _telegram_utf16_units(rendered) <= _MAX_REPLY_UNITS < 4096
    assert "已知余额合计：50.00（2/2 个账号）" in balance_text
    assert "确认奖励合计：$10.00" in batch_text


@pytest.mark.parametrize("cmd,expected_present,expected_absent", [
    ("状态 1", ["#1 阿***", "签到成功"], ["#2", "#3", "阿尔法主号"]),
    ("/status 2", ["#2 贝***", "签到失败"], ["#1", "#3", "贝塔副号"]),
    ("状态 anyrouter", ["#2 贝***", "#3 伽***"], ["#1", "贝塔副号"]),
    ("/status AgentRouter", ["#1 阿***"], ["#2", "#3"]),
    ("余额 1", ["#1 阿***", "120.50", "已知余额合计：120.50（1/1 个账号）"], ["#2", "#3", "阿尔法主号"]),
    ("/balance ANYROUTER", ["#2 贝***", "#3 伽***", "已知余额合计：40.00（1/2 个账号）"], ["#1"]),
    ("余额 AnyRouter", ["#2 贝***", "#3 伽***"], ["#1"]),
])
async def test_status_and_balance_filter_by_account_id_or_exact_site(bot_env, cmd, expected_present, expected_absent):
    reply = await bot_env.router.handle("telegram", "reader", "tg-chat", cmd, f"m-{cmd}")
    assert reply is not None
    for needle in expected_present:
        assert needle in reply
    for forbidden in expected_absent:
        assert forbidden not in reply
    bot_env.checkin.submit_batch.assert_not_awaited()
    bot_env.checkin.trigger_checkin.assert_not_awaited()
    bot_env.checkin.trigger_all.assert_not_awaited()
    bot_env.accounts.pause.assert_not_called()
    bot_env.accounts.resume.assert_not_called()


async def test_filter_empty_site_and_not_found_never_echo_user_input(bot_env):
    empty_reply = await bot_env.router.handle("telegram", "reader", "tg-chat", "状态 EmptySite", "empty-1")
    assert empty_reply == "该站点暂无账号。"
    empty_bal = await bot_env.router.handle("telegram", "reader", "tg-chat", "余额 empty-site", "empty-2")
    assert empty_bal == "该站点暂无账号。"

    # Account name, substring, and unknown secrets must not match or be echoed back.
    for index, raw in enumerate(("状态 阿尔法主号", "状态 agent", "余额 secret-token-xyz", "状态 999")):
        reply = await bot_env.router.handle("telegram", "reader", "tg-chat", raw, f"miss-{index}")
        assert "未找到" in reply
        assert "secret-token-xyz" not in reply
        assert "阿尔法主号" not in reply


async def test_filter_rejects_ambiguous_site_names_and_id_site_collisions(bot_env):
    bot_env.sites.list_sites.return_value = [
        {"key": "site-a", "name": "SharedName"},
        {"key": "site-b", "name": "SharedName"},
        {"key": "1", "name": "NumericSite"},
        {"key": "other", "name": "2"},
    ]
    for index, command in enumerate((
        "状态 SharedName",
        "余额 sharedname",
        "状态 1",        # collides with account id=1 and site key='1'
        "余额 2",        # collides with account id=2 and site name='2'
    )):
        reply = await bot_env.router.handle("telegram", "reader", "tg-chat", command, f"amb-{index}")
        assert "歧义" in reply
        assert "SharedName" not in reply
        assert "NumericSite" not in reply


@pytest.mark.parametrize("user,chat", [("unknown", "tg-chat"), ("disabled", "tg-chat"), ("reader", "wrong-chat")])
async def test_filtered_queries_preserve_silent_allowlist_and_chat_scope(bot_env, user, chat):
    assert await bot_env.router.handle("telegram", user, chat, "状态 1", f"s-{user}-{chat}") is None
    assert await bot_env.router.handle("telegram", user, chat, "余额 agentrouter", f"b-{user}-{chat}") is None
    bot_env.accounts.list_accounts.assert_not_called()
    bot_env.sites.list_sites.assert_not_called()


async def test_filtered_queries_reuse_real_public_views_without_credential_leak(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "real-views.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "secret.key")
    now = datetime(2026, 11, 29, 4, tzinfo=UTC)
    clock = lambda: now
    gate = BotAdminGate(factory, clock=clock)
    with factory() as session:
        session.add(BotBindingModel(platform="feishu", user_id="reader", chat_id="chat", is_admin=False))
        session.commit()
    accounts = AccountService(factory, box, clock=clock)
    sites = SiteService(factory, box, clock=clock)
    first = accounts.create_account(
        name="真实甲", site_key="agentrouter", jitter_seconds=0,
        credentials={"auth_type": "password", "username": "u@example.com", "password": "super-secret-pwd"},
    )
    second = accounts.create_account(
        name="真实乙", site_key="anyrouter", jitter_seconds=0,
        credentials={"auth_type": "session", "cookies": {"session": "super-secret-cookie"}},
    )
    runner = SimpleNamespace(execute=AsyncMock())
    checkins = CheckinService(factory, runner, clock=clock)
    router = CommandRouter(accounts, checkins, sites, gate, clock=clock)
    try:
        reply_id = await router.handle("feishu", "reader", "chat", f"状态 {first['id']}", "real-1")
        assert f"#{first['id']} 真***" in reply_id
        assert f"#{second['id']}" not in reply_id
        assert "super-secret-pwd" not in reply_id and "真实甲" not in reply_id

        reply_site = await router.handle("feishu", "reader", "chat", "余额 AnyRouter", "real-2")
        assert f"#{second['id']} 真***" in reply_site
        assert f"#{first['id']}" not in reply_site
        assert "super-secret-cookie" not in reply_site and "真实乙" not in reply_site
        runner.execute.assert_not_awaited()
    finally:
        await router.stop()
        await checkins.stop()
        engine.dispose()
