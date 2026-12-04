"""Natural commands, nonblocking replies and silent two-phase Web invitations."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlmodel import Session, select

from checkin_app.bot.commands import BotAdminGate, CommandRouter, parse_command
from checkin_app.bot.feishu_ws import FeishuBotService
from checkin_app.bot.models import BotBindingRequestModel
from checkin_app.bot.telegram_poll import TelegramPollService
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import BotBindingModel, BotMessageModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import BalanceSnapshot, CheckinOutcome, CheckinStatus, VerificationEvidence


@pytest.fixture
async def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "interactive.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [datetime(2026, 11, 29, 4, tzinfo=UTC)]
    gate = BotAdminGate(factory, clock=lambda: now[0])
    with factory() as session:
        session.add(BotBindingModel(platform="feishu", user_id="admin", chat_id="chat", is_admin=True))
        session.add(BotBindingModel(platform="telegram", user_id="13", chat_id="12", is_admin=True))
        session.add(BotBindingModel(platform="telegram", user_id="reader", chat_id="12"))
        session.commit()
    accounts = Mock()
    accounts.list_accounts.return_value = [
        {"id": 1, "name": "主账号甲", "enabled": True, "site_key": "agentrouter", "timezone": "Asia/Shanghai",
         "latest_run": {"status": "success", "started_at": now[0], "balance_after": {"quota": 125}, "reward": 25}},
        {"id": 2, "name": "主账号乙", "enabled": True, "site_key": "anyrouter", "timezone": "UTC", "latest_run": {}},
    ]
    finish = asyncio.Event()
    final = {"id": "job-one", "status": "completed", "total": 2, "completed": 2, "results": [
        {"account_id": 1, "site_key": "agentrouter", "status": "success", "reward": 25,
         "balance_before": {"quota": 100, "used": 0}, "balance_after": {"quota": 125, "used": 2},
         "balance_delta": 27, "usage": 2},
        {"account_id": 2, "site_key": "anyrouter", "status": "unverified", "reward": None,
         "balance_before": {"quota": 80}, "balance_after": {"quota": 90}, "balance_delta": 11, "usage": 1},
    ]}
    async def wait(job_id):
        await finish.wait()
        return final
    jobs = SimpleNamespace(
        submit_batch=AsyncMock(return_value={"id": "job-one", "status": "queued", "total": 2, "completed": 0, "results": []}),
        wait_batch=AsyncMock(side_effect=wait),
        get_stats=Mock(return_value={"success": 1, "failed": 0, "reward": 25, "total_reward": 25}),
    )
    sites = SimpleNamespace(list_sites=Mock(return_value=[{"key": "agentrouter", "name": "AgentRouter"}]))
    router = CommandRouter(accounts, jobs, sites, gate, clock=lambda: now[0])
    yield SimpleNamespace(factory=factory, gate=gate, accounts=accounts, jobs=jobs, router=router,
                          finish=finish, final=final, now=now)
    await router.stop()
    engine.dispose()


def binding_id(env, user="admin"):
    return next(row["id"] for row in env.gate.list_bindings() if row["user_id"] == user)


async def finish_replies(env):
    env.finish.set()
    await asyncio.wait_for(asyncio.gather(*tuple(env.router._followups)), 2)


@pytest.mark.parametrize("raw,expected,argument", [
    ("签到", "checkin", ""), ("状态", "status", ""), ("余额", "balance", ""), ("统计", "stats", ""),
    ("暂停 1", "pause", "1"), ("恢复 1", "resume", "1"), ("帮助", "help", ""), ("绑定 code", "bind", "code"),
    ("<at user_id='bot'>机器人</at> 签到 1", "checkin", "1"), ("@_user_1 余额", "balance", ""),
    ("/checkin@MyBot 1", "checkin", "1"),
    (json.dumps({"zh_cn": {"content": [[{"tag": "at", "user_id": "bot"}, {"tag": "text", "text": "状态"}]]}}, ensure_ascii=False), "status", ""),
])
def test_exact_natural_command_aliases(raw, expected, argument):
    assert parse_command(raw) == (expected, argument)


@pytest.mark.parametrize("raw", ["请签到", "今天的状态如何", "签到成功", "密码=secret", "Cookie: session=secret", "/cookie secret", "session=secret", ""])
def test_no_fuzzy_parsing_or_credential_commands(raw):
    assert parse_command(raw)[0] is None


async def test_bare_mutations_preserve_reader_restriction_and_missing_id_denies_write(env):
    for index, command in enumerate(("签到", "签到 1", "暂停 1", "恢复 1")):
        assert "仅管理员" in await env.router.handle("telegram", "reader", "12", command, index)
    assert "消息标识缺失" in await env.router.handle("feishu", "admin", "chat", "签到", None)
    env.jobs.submit_batch.assert_not_awaited()
    env.accounts.pause.assert_not_called()
    env.accounts.resume.assert_not_called()


async def test_batch_receipt_returns_before_completion_and_final_has_distinct_accounts_and_totals(env):
    replies = []
    async def reply(text):
        replies.append(text)
    assert await asyncio.wait_for(env.router.handle("feishu", "admin", "chat", "签到", "batch", reply_callback=reply), 1) is None
    assert len(replies) == 1 and "已受理" in replies[0] and "同站串行" in replies[0]
    assert not env.finish.is_set()
    # A slow batch no longer prevents status commands or consumes their IDs.
    assert "今日状态" in await env.router.handle("feishu", "admin", "chat", "状态", "status")
    await finish_replies(env)
    assert len(replies) == 2
    final = replies[1]
    assert "成功 1" in final and "待核验 1" in final and "确认奖励合计：$25.00" in final
    assert "已知余额合计：$215.00" in final and "#1 主***" in final and "#2 主***" in final
    assert "余额池变动 +27.00（参考）" in final and "期间消耗 2.00" in final
    assert "主账号甲" not in final and "主账号乙" not in final
    env.jobs.submit_batch.assert_awaited_once()
    assert env.jobs.submit_batch.await_args.kwargs["trigger"] == "bot"
    assert env.jobs.submit_batch.await_args.kwargs["request_id"].startswith("bot-")


@pytest.mark.parametrize("command,field,value", [("签到 1", "account_id", 1), ("签到 AgentRouter", "site_key", "agentrouter")])
async def test_single_and_site_use_same_async_job_entry(env, command, field, value):
    accepted = await env.router.handle("feishu", "admin", "chat", command, command)
    assert "已受理" in accepted
    assert env.jobs.submit_batch.await_args.kwargs[field] == value
    env.jobs.wait_batch.assert_not_awaited()
    assert not env.router._followups


async def test_duplicate_and_restarted_router_do_not_resubmit_async_batch(env):
    assert "已受理" in await env.router.handle("feishu", "admin", "chat", "签到", "unique")
    assert await env.router.handle("feishu", "admin", "chat", "签到", "unique") is None
    restarted = CommandRouter(env.accounts, env.jobs, env.router.site_service, env.gate)
    assert await restarted.handle("feishu", "admin", "chat", "签到", "unique") is None
    env.jobs.submit_batch.assert_awaited_once()


async def test_receipt_failure_does_not_replay_business_or_log_secret(env, caplog):
    replies = []
    async def reply(text):
        replies.append(text)
        if len(replies) == 1:
            raise OSError("bot-token-private")
    await env.router.handle("feishu", "admin", "chat", "签到", "reply-failure", reply_callback=reply)
    await finish_replies(env)
    assert len(replies) == 2 and "结果" in replies[-1]
    env.jobs.submit_batch.assert_awaited_once()
    assert "bot-token-private" not in caplog.text


@pytest.mark.parametrize("action", ["admin", "disable", "delete", "scope"])
async def test_delayed_results_recheck_revoked_permissions_and_chat_scope(env, action):
    replies = []
    await env.router.handle("feishu", "admin", "chat", "签到", action, reply_callback=lambda text: replies.append(text))
    identifier = binding_id(env)
    if action == "admin":
        env.gate.set_admin(identifier, False)
    elif action == "disable":
        env.gate.set_enabled(identifier, False)
    elif action == "delete":
        env.gate.delete_binding(identifier)
    else:
        with env.factory() as session:
            bound = session.get(BotBindingModel, identifier)
            bound.chat_id = "other-chat"
            session.add(bound)
            session.commit()
    await finish_replies(env)
    assert len(replies) == 1 and "已受理" in replies[0]


async def test_permission_rechecked_after_async_account_lookup_before_mutation(env):
    accounts = env.accounts.list_accounts.return_value
    async def lookup():
        env.gate.set_admin(binding_id(env), False)
        return accounts
    env.accounts.list_accounts = AsyncMock(side_effect=lookup)
    assert "权限已变更" in await env.router.handle("feishu", "admin", "chat", "签到", "revoke-during-lookup")
    env.jobs.submit_batch.assert_not_awaited()


async def test_platform_stop_cancels_only_its_waiters_not_other_bot(env):
    feishu, telegram = [], []
    await env.router.handle("feishu", "admin", "chat", "签到", "fs", reply_callback=lambda text: feishu.append(text))
    await env.router.handle("telegram", "13", "12", "签到", "tg", reply_callback=lambda text: telegram.append(text))
    await env.router.stop(platform="telegram")
    assert set(env.router._followups.values()) == {"feishu"}
    assert await env.router.handle("telegram", "13", "12", "状态", "stopped") is None
    await finish_replies(env)
    assert len(feishu) == 2 and len(telegram) == 1
    assert env.jobs.submit_batch.await_count == 2


async def test_telegram_poll_accepts_next_command_while_batch_is_waiting(env):
    poll_continues = asyncio.Event()
    calls, replies = [], []
    class Bot:
        async def getUpdates(self, offset, timeout):
            calls.append(offset)
            if offset is None:
                return [
                    {"update_id": 10, "message": {"message_id": 1, "chat": {"id": 12}, "from": {"id": 13}, "text": "签到"}},
                    {"update_id": 11, "message": {"message_id": 2, "chat": {"id": 12}, "from": {"id": 13}, "text": "状态"}},
                ]
            poll_continues.set()
            await asyncio.Future()
        async def sendMessage(self, chat_id, text):
            replies.append((chat_id, text))
    service = TelegramPollService(Bot(), env.router)
    await service.start()
    try:
        await asyncio.wait_for(poll_continues.wait(), 2)
        assert service.offset == 12 and calls == [None, 12] and not env.finish.is_set()
        assert "已受理" in replies[0][1] and "今日状态" in replies[1][1]
        await finish_replies(env)
        assert len(replies) == 3 and "确认奖励合计" in replies[-1][1]
    finally:
        await service.stop()
    assert not env.router._followups


async def test_feishu_adapter_sends_receipt_and_final_once_without_duplicate(env):
    sender = SimpleNamespace(send_text=AsyncMock())
    service = FeishuBotService("app", "secret", env.router, sender=sender)
    await asyncio.wait_for(service._on_message("admin", "chat", "签到", "feishu-batch"), 1)
    assert sender.send_text.await_count == 1 and "已受理" in sender.send_text.await_args.kwargs["text"]
    await finish_replies(env)
    assert sender.send_text.await_count == 2 and "确认奖励合计" in sender.send_text.await_args.kwargs["text"]
    await service.stop()
    assert not env.router._followups


async def test_telegram_proxy_is_passed_only_to_owned_telegram_client(monkeypatch, env):
    created = []
    class FakeTelegram:
        def __init__(self, token, *, transport=None, proxy=None):
            created.append((token, transport, proxy))
        async def aclose(self):
            pass
    monkeypatch.setattr("checkin_app.bot.telegram_poll.TelegramBot", FakeTelegram)
    proxy = "socks5h://tg-user:tg-proxy-secret@proxy.example:1080"
    service = TelegramPollService("token-private", env.router, proxy=proxy)
    assert created == [("token-private", None, proxy)]
    await service.stop()


async def test_invitation_captures_unknown_identity_silently_and_requires_web_approval(env):
    code = env.gate.generate_invitation("telegram")
    with env.factory() as session:
        issued = session.exec(select(BotBindingRequestModel)).one()
        assert issued.status == "issued" and issued.code_hash and issued.code_hash != code
        assert code not in json.dumps(issued.model_dump(), default=str)
    assert await env.router.handle("telegram", "new-user", "new-chat", f"绑定 {code}", "claim") is None
    assert env.gate.get_binding("telegram", "new-user", "new-chat") is None
    candidate = env.gate.list_binding_requests()[0]
    assert set(candidate) == {"id", "platform", "user_id", "chat_id", "created_at", "submitted_at", "expires_at"}
    assert candidate["user_id"] == "new-user" and candidate["chat_id"] == "new-chat"
    assert code not in json.dumps(candidate, default=str)
    with env.factory() as session:
        assert session.get(BotBindingRequestModel, candidate["id"]).code_hash is None
        assert session.exec(select(BotMessageModel).where(BotMessageModel.message_id == "claim")).one().status == "completed"
    env.accounts.list_accounts.assert_not_called()
    env.jobs.submit_batch.assert_not_awaited()
    approved = env.gate.approve_binding_request(candidate["id"])
    assert approved.enabled and not approved.is_admin
    assert "今日状态" in await env.router.handle("telegram", "new-user", "new-chat", "状态", "query")
    assert "仅管理员" in await env.router.handle("telegram", "new-user", "new-chat", "签到", "write")
    assert await env.router.handle("telegram", "new-user", "another-chat", "状态", "wrong-chat") is None
    with pytest.raises(LookupError):
        env.gate.approve_binding_request(candidate["id"], is_admin=True)


async def test_invitation_invalid_wrong_platform_expired_and_reuse_remain_silent(env):
    code = env.gate.generate_invitation("telegram", ttl_seconds=1)
    assert await env.router.handle("feishu", "outsider", "chat", f"绑定 {code}", "wrong-platform") is None
    assert await env.router.handle("telegram", "outsider", "chat", "绑定 fake-code", "invalid") is None
    assert env.gate.list_binding_requests() == []
    env.now[0] += timedelta(seconds=2)
    assert await env.router.handle("telegram", "outsider", "chat", f"绑定 {code}", "expired") is None
    assert env.gate.list_binding_requests() == []
    fresh = env.gate.generate_invitation("telegram")
    assert env.gate.capture_binding_request(fresh, "telegram", "first", "chat", message_id="first")
    assert not env.gate.capture_binding_request(fresh, "telegram", "second", "chat", message_id="second")
    candidate = env.gate.list_binding_requests()[0]
    env.gate.reject_binding_request(candidate["id"])
    assert env.gate.list_binding_requests() == [] and env.gate.get_binding("telegram", "first", "chat") is None
    env.jobs.submit_batch.assert_not_awaited()


async def test_invitation_and_web_approval_are_atomic_under_threads(env):
    code = env.gate.generate_invitation("telegram")
    captured = await asyncio.gather(*[
        asyncio.to_thread(env.gate.capture_binding_request, code, "telegram", user, "chat", message_id=user)
        for user in ("a", "b")
    ])
    assert sum(captured) == 1
    candidate = env.gate.list_binding_requests()[0]
    def approve():
        try:
            return env.gate.approve_binding_request(candidate["id"], is_admin=True)
        except LookupError:
            return None
    approved = await asyncio.gather(asyncio.to_thread(approve), asyncio.to_thread(approve))
    assert sum(binding is not None for binding in approved) == 1
    assert env.gate.get_binding("telegram", candidate["user_id"], "chat").is_admin
    with env.factory() as session:
        assert len(session.exec(select(BotMessageModel)).all()) == 1


async def test_invitation_restart_and_message_dedup_do_not_create_second_candidate(env):
    first, second = env.gate.generate_invitation("telegram"), env.gate.generate_invitation("telegram")
    restarted = BotAdminGate(env.factory, clock=lambda: env.now[0])
    assert restarted.capture_binding_request(first, "telegram", "user", "chat", message_id="same-message")
    assert not restarted.capture_binding_request(second, "telegram", "user", "chat", message_id="same-message")
    assert len(restarted.list_binding_requests()) == 1
    # The failed duplicate transaction did not consume the second invitation.
    assert restarted.capture_binding_request(second, "telegram", "user", "chat", message_id="another-message")
    assert len(restarted.list_binding_requests()) == 2


async def test_candidate_expiration_prevents_delayed_approval_and_admin_flag_is_explicit(env):
    code = env.gate.generate_invitation("feishu", ttl_seconds=1)
    assert env.gate.capture_binding_request(code, "feishu", "candidate", "chat")
    candidate = env.gate.list_binding_requests()[0]
    with pytest.raises(ValueError):
        env.gate.approve_binding_request(candidate["id"], is_admin="true")
    env.now[0] += timedelta(seconds=2)
    assert env.gate.list_binding_requests() == []
    with pytest.raises(LookupError):
        env.gate.approve_binding_request(candidate["id"], is_admin=True)
    assert env.gate.get_binding("feishu", "candidate", "chat") is None


async def test_approval_does_not_widen_or_change_existing_user_wide_permissions(env):
    with env.factory() as session:
        session.add(BotBindingModel(platform="telegram", user_id="wide", is_admin=True))
        session.commit()
    code = env.gate.generate_invitation("telegram")
    assert await env.router.handle("telegram", "wide", "specific-chat", f"绑定 {code}", "wide-claim") is None
    candidate = env.gate.list_binding_requests()[0]
    bound = env.gate.approve_binding_request(candidate["id"])
    assert bound.chat_id == "specific-chat" and not bound.is_admin
    assert env.gate.get_binding("telegram", "wide", "specific-chat").is_admin is False
    assert env.gate.get_binding("telegram", "wide", "other-chat").is_admin is True


@pytest.mark.parametrize("ttl", [0, 3601, True, "600"])
async def test_invalid_invitation_expiration_is_rejected(env, ttl):
    with pytest.raises(ValueError):
        env.gate.generate_invitation("telegram", ttl_seconds=ttl)


async def test_bounded_batch_details_keep_totals_without_disclosing_names(env):
    results = [{"account_id": i, "status": "success", "reward": 25, "balance_after": {"quota": 125}} for i in range(100)]
    accounts = [{"id": i, "name": "主账号" + str(i)} for i in range(100)]
    text = env.router._batch_reply(results, accounts)
    assert "成功 100" in text and "确认奖励合计：$2500.00" in text
    assert "另有" in text and len(text) < 4096 and "主账号" not in text


async def test_money_totals_sum_raw_numbers_before_display_rounding(env):
    results = [{"account_id": i, "status": "success", "reward": 0.006,
                "balance_after": {"quota": 0.006}} for i in range(1, 4)]
    accounts = [{"id": i, "name": "主账号", "latest_run": result} for i, result in enumerate(results, 1)]
    text = env.router._batch_reply(results, accounts)
    assert "确认奖励合计：$0.02" in text and "已知余额合计：$0.02" in text
    assert "已知余额合计：0.02" in env.router._balance(accounts)


@pytest.mark.parametrize("result,expected", [
    ({"status": "success"}, "未知"),
    ({"status": "success", "reward": None}, "未知"),
    ({"status": "success", "reward": 0, "reward_known": False}, "未知"),
    ({"status": "success", "reward": 0, "reward_known": True}, "0.00"),
    ({"status": "already", "reward": 0, "reward_known": True}, "0.00"),
    ({"status": "success", "reward": 25}, "25.00"),
    ({"status": "unverified", "reward": 25, "reward_known": True}, "未知"),
    ({"status": "success", "reward": float("nan")}, "未知"),
    ({"status": "success", "reward": float("inf")}, "未知"),
    ({"status": "success", "reward": True}, "未知"),
])
async def test_reward_known_flag_and_explicit_zero_never_confuse_unknown(env, result, expected):
    result = {"account_id": 1, **result}
    text = env.router._batch_reply([result], env.accounts.list_accounts.return_value)
    assert f"确认奖励合计：${expected}" in text and f"确认奖励 ${expected}" in text
    account = {"id": 1, "name": "主账号", "latest_run": result}
    assert f"最近确认奖励 {expected}" in env.router._balance([account])


@pytest.mark.parametrize("balance", [None, True, float("inf"), float("nan")])
async def test_unknown_balances_do_not_imply_confirmed_zero_or_nonfinite_output(env, balance):
    result = {"account_id": 1, "status": "unverified", "balance_after": {"quota": balance}}
    assert "已知余额合计：$未知（0/1 个账号）" in env.router._batch_reply([result], [])
    account = {"id": 1, "name": "主账号", "latest_run": result}
    assert "已知余额合计：未知（0/1 个账号）" in env.router._balance([account])


async def test_zero_available_balance_does_not_fall_back_to_before_or_fake_reward(env):
    latest = {"status": "success", "reward": 0, "reward_known": False,
              "balance_before": {"quota": 80}, "balance_after": 0}
    text = env.router._balance([{"id": 1, "name": "主账号", "latest_run": latest}])
    assert "已知余额合计：0.00" in text and "最近确认奖励 未知" in text
    assert "可用余额净变动 -80.00" in text


async def test_sum_overflow_stays_unknown_instead_of_breaking_reply(env):
    results = [{"account_id": i, "status": "success", "reward": 1e308,
                "balance_after": {"quota": 1e308}} for i in (1, 2)]
    text = env.router._batch_reply(results, [])
    assert "确认奖励合计：$未知" in text and "已知余额合计：$未知" in text


@pytest.fixture
async def native(env, tmp_path):
    """Real encrypted AccountService + runner + durable batch API; no network."""
    clock = lambda: env.now[0]
    box = SecretBox(tmp_path / "bot-integration.key")
    accounts = AccountService(env.factory, box, clock=clock)
    account = accounts.create_account(name="主账号集成", site_key="agentrouter", jitter_seconds=0,
                                      credentials={"auth_type": "session", "cookies": {"session": "test-session-only"}})
    entered, release, calls = asyncio.Event(), asyncio.Event(), []
    outcome = CheckinOutcome(CheckinStatus.SUCCESS, "confirmed locally", balance_before=BalanceSnapshot(quota=100),
                             balance_after=BalanceSnapshot(quota=125), balance_delta=25,
                             verification=VerificationEvidence(reward_confirmed=25))
    async def provider(*args, **kwargs):
        calls.append(args[0].key)
        entered.set()
        await release.wait()
        return outcome
    runner = CheckinRunner(env.factory, box, run_checkin_fn=provider, clock=clock, site_interval=(0, 0))
    service = CheckinService(env.factory, runner, clock=clock)
    router = CommandRouter(accounts, service, SiteService(env.factory, box), env.gate, clock=clock)
    yield SimpleNamespace(accounts=accounts, account=account, service=service, router=router,
                          entered=entered, release=release, calls=calls, outcome=outcome)
    await router.stop()
    await service.stop()


async def test_real_batch_entry_id_replay_final_reward_and_same_day_already(native, env):
    replies = []
    assert await native.router.handle("feishu", "admin", "chat", "签到", "real-batch",
                                      reply_callback=lambda text: replies.append(text)) is None
    assert len(replies) == 1 and "已受理" in replies[0]
    await asyncio.wait_for(native.entered.wait(), 2)
    job = native.service.list_batches()[0]
    assert job["trigger"] == "bot" and job["total"] == 1 and not job["results"]
    assert "今日状态" in await native.router.handle("feishu", "admin", "chat", "状态", "real-query")
    restarted = CommandRouter(native.accounts, native.service, native.router.site_service, env.gate)
    assert await restarted.handle("feishu", "admin", "chat", "签到", "real-batch") is None
    assert len(native.service.list_batches()) == 1 and native.calls == ["agentrouter"]
    native.release.set()
    await asyncio.wait_for(asyncio.gather(*tuple(native.router._followups)), 2)
    final = native.service.get_batch(job["id"])
    assert final["status"] == "completed" and final["reward"] == 25
    assert final["results"][0]["reward_known"] is True and final["results"][0]["run_id"]
    assert len(replies) == 2 and "确认奖励合计：$25.00" in replies[-1]
    # Re-verification is explicit new business, but must not count old money again.
    native.outcome.status = CheckinStatus.ALREADY
    await native.router.handle("feishu", "admin", "chat", "签到", "new-explicit-message",
                               reply_callback=lambda text: replies.append(text))
    await asyncio.wait_for(asyncio.gather(*tuple(native.router._followups)), 2)
    assert "确认奖励合计：$0.00" in replies[-1] and len(native.calls) == 2
    with env.factory() as session:
        runs = session.exec(select(RunLogModel).order_by(RunLogModel.id)).all()
        assert [run.reward for run in runs] == [25, 0]
    await restarted.stop()


async def test_stopping_bot_reply_waiter_does_not_cancel_owned_business_batch(native, env):
    replies = []
    await native.router.handle("feishu", "admin", "chat", "签到", "survive-bot-stop",
                               reply_callback=lambda text: replies.append(text))
    await asyncio.wait_for(native.entered.wait(), 2)
    job = native.service.list_batches()[0]
    await native.router.stop(platform="feishu")
    assert not native.router._followups and native.service.get_batch(job["id"])["status"] == "running"
    native.release.set()
    final = await asyncio.wait_for(native.service.wait_batch(job["id"]), 2)
    assert final["status"] == "completed" and final["reward"] == 25
    assert len(replies) == 1 and native.calls == ["agentrouter"]
    # Restart cannot reconstruct a reply by replaying the accepted operation.
    restarted = CommandRouter(native.accounts, native.service, native.router.site_service, env.gate)
    assert await restarted.handle("feishu", "admin", "chat", "签到", "survive-bot-stop") is None
    assert len(native.service.list_batches()) == 1
    await restarted.stop()
