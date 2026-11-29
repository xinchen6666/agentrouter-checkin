"""Offline command routing, DB allowlists and D-07 credential boundaries."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlmodel import Session, select

from checkin_app.bot.commands import BotAdminGate, CommandRouter
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import BotBindingModel
from checkin_app.providers.types import CheckinOutcome, CheckinStatus


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "bot.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    now = [datetime(2026, 11, 29, 4, tzinfo=UTC)]
    gate = BotAdminGate(factory, clock=lambda: now[0])
    with factory() as session:
        session.add(BotBindingModel(platform="feishu", user_id="admin", chat_id="chat", is_admin=True))
        session.add(BotBindingModel(platform="telegram", user_id="query", is_admin=False))
        session.add(BotBindingModel(platform="feishu", user_id="disabled", chat_id="chat", enabled=False))
        session.commit()
    accounts = Mock()
    accounts.list_accounts.return_value = [{"id": 1, "name": "主账号", "enabled": True, "site_key": "agentrouter", "timezone": "Asia/Shanghai", "next_run_at": now[0] + timedelta(hours=2), "latest_run": {"status": "success", "started_at": now[0], "balance_after": {"quota": 50}}}]
    accounts.pause.return_value = {"enabled": False}
    accounts.resume.return_value = {"enabled": True, "manual_hold": False}
    checkin = SimpleNamespace(trigger_checkin=AsyncMock(return_value=CheckinOutcome(CheckinStatus.SUCCESS, "ok")), trigger_all=AsyncMock(return_value=[{"account_id": 1, "status": "success"}]), get_stats=Mock(return_value={"success": 2, "failed": 1, "unverified": 1, "manual_required": 0, "reward": 25, "total_reward": 100}))
    sites = SimpleNamespace(list_sites=Mock(return_value=[{"key": "agentrouter", "name": "AgentRouter"}]))
    router = CommandRouter(accounts, checkin, sites, gate, clock=lambda: now[0])
    yield factory, gate, router, accounts, checkin, now
    engine.dispose()


async def call(env, text, *, user="admin", platform="feishu", chat="chat", mid="m"):
    return await env[2].handle(platform, user, chat, text, mid)


async def test_message_id_dedup_before_simultaneous_command_execution(env):
    event = asyncio.Event()
    async def run(*args, **kwargs):
        await event.wait()
        return CheckinOutcome(CheckinStatus.SUCCESS, "ok")
    env[4].trigger_checkin.side_effect = run
    task = asyncio.create_task(call(env, "/签到 主账号"))
    await asyncio.sleep(0)
    assert await call(env, "/签到 主账号") is None
    event.set()
    assert "签到成功" in await task
    env[4].trigger_checkin.assert_awaited_once_with(1, trigger="bot")


async def test_dedup_lru_keeps_only_200_and_scopes_chat(env):
    for i in range(201):
        assert await call(env, "/帮助", mid=f"m{i}")
    assert len(env[2]._seen) == 200
    assert await call(env, "/帮助", mid="m1") is None
    assert await call(env, "/帮助", mid="m0") is None
    assert await call(env, "/状态", user="query", platform="telegram", chat="newchat", mid="m1")


@pytest.mark.parametrize("user,chat", [("unknown", "chat"), ("disabled", "chat"), ("admin", "other-group")])
async def test_d7_outside_allowlist_is_silent_including_bind(env, user, chat):
    # D-07: even /bind and unknown commands reveal no existence to outsiders.
    assert await call(env, "/bind code", user=user, chat=chat) is None
    assert await call(env, "/checkin", user=user, chat=chat) is None
    env[4].trigger_all.assert_not_awaited()
    env[3].list_accounts.assert_not_called()


@pytest.mark.parametrize("command", ["/签到 主账号", "/checkin", "/pause 1", "/resume 1"])
async def test_non_admin_cannot_mutate(env, command):
    result = await call(env, command, user="query", platform="telegram", chat="anything")
    assert "仅管理员" in result
    env[4].trigger_checkin.assert_not_awaited()
    env[4].trigger_all.assert_not_awaited()
    env[3].pause.assert_not_called()
    env[3].resume.assert_not_called()


@pytest.mark.parametrize("command,needle", [("/status", "今日状态"), ("/状态", "下次 11-29 14:00"), ("/balance", "50.00"), ("/余额", "已知余额合计"), ("/stats", "累计确认奖励：100.00"), ("/统计", "今日统计"), ("/help", "凭据更新请登录 Web 管理台"), ("/帮助", "/checkin"), ("/bind", "生成绑定码请到 Web 管理台"), ("/绑定", "Web 管理台")])
async def test_query_commands_reply_and_mask_account_name(env, command, needle):
    reply = await call(env, command)
    assert needle in reply and "主账号" not in reply


async def test_single_site_all_checkin_and_running_message(env):
    assert "签到成功" in await call(env, "/签到 1", mid=1)
    env[4].trigger_checkin.assert_awaited_once_with(1, trigger="bot")
    assert "签到成功" in await call(env, "/checkin AgentRouter", mid=2)
    env[4].trigger_all.assert_awaited_with(site_key="agentrouter", trigger="bot")
    assert "签到成功" in await call(env, "/checkin", mid=3)
    env[4].trigger_all.assert_awaited_with(trigger="bot")
    env[4].trigger_checkin.return_value = "already_running"
    assert "该账号正在执行中" in await call(env, "/签到 主账号", mid=4)


async def test_pause_resume_aliases_and_manual_hold_stays_explicit(env):
    assert "已暂停" in await call(env, "/暂停 1", mid=1)
    env[3].pause.assert_called_once_with(1)
    env[3].resume.return_value["manual_hold"] = True
    assert "仍需到 Web 管理台" in await call(env, "/resume 主账号", mid=2)
    env[3].resume.assert_called_once_with(1)


@pytest.mark.parametrize("raw", ["<at user_id=\"ou_bot\">bot</at> /签到 1", "@_user_1 /签到 1", "/checkin@MyBot 1", json.dumps({"zh_cn": {"title": "", "content": [[{"tag": "at", "user_id": "bot"}, {"tag": "text", "text": "/签到 1"}]]}}, ensure_ascii=False)])
async def test_feishu_mentions_rich_text_and_telegram_bot_suffix(env, raw):
    assert "签到成功" in await call(env, raw)
    env[4].trigger_checkin.assert_awaited_once_with(1, trigger="bot")


async def test_unknown_and_secret_commands_never_echo_user_input(env):
    # D-07: credentials are not accepted or repeated back by any command.
    reply = await call(env, "/cookie secret-cookie-value")
    assert "secret-cookie-value" not in reply and "Web 管理台" in reply
    env[4].trigger_checkin.assert_not_awaited()
    assert "请指定账号" in await call(env, "/pause", mid=2)
    assert "未找到" in await call(env, "/checkin no-such-account", mid=3)


async def test_yesterdays_status_is_not_todays_status(env):
    env[3].list_accounts.return_value[0]["latest_run"]["started_at"] -= timedelta(days=1)
    assert "今日未运行" in await call(env, "/状态")


def test_web_binding_code_consumed_once_and_expiration_identity_rejected(env):
    factory, gate, _, _, _, now = env
    code = gate.generate_binding_code("telegram", "new-user")
    assert gate.get_binding("telegram", "new-user", "new-chat") is None
    assert gate.consume_binding_code(code, "feishu", "new-user", "new-chat") is None
    assert gate.consume_binding_code(code, "telegram", "wrong-user", "new-chat") is None
    bound = gate.consume_binding_code(code, "telegram", "new-user", "new-chat")
    assert bound.enabled and not bound.is_admin and bound.binding_code is bound.expires_at is None
    assert gate.get_binding("telegram", "new-user", "new-chat")
    assert gate.consume_binding_code(code, "telegram", "new-user", "new-chat") is None
    expired = gate.generate_binding_code("telegram", "expired", ttl_seconds=1)
    now[0] += timedelta(seconds=2)
    assert gate.consume_binding_code(expired, "telegram", "expired", "new-chat") is None
    with factory() as session:
        assert len(session.exec(select(BotBindingModel).where(BotBindingModel.user_id == "new-user")).all()) == 1


def test_binding_list_projects_only_bound_identities_and_lifecycle(env):
    _, gate, _, _, _, _ = env
    pending = gate.generate_binding_code("feishu", "pending")
    rows = gate.list_bindings()
    assert len(rows) == 3
    assert all(set(row) == {"id", "platform", "user_id", "chat_id", "display_name", "enabled", "is_admin", "created_at"} for row in rows)
    assert pending not in json.dumps(rows, default=str)
    assert "pending" not in {row["user_id"] for row in rows}
    identifier = next(row["id"] for row in rows if row["user_id"] == "query")
    assert gate.set_admin(identifier, True).is_admin
    assert gate.set_enabled(identifier, False).enabled is False
    assert gate.get_binding("telegram", "query") is None
    assert gate.set_enabled(identifier, True).enabled
    assert gate.get_binding("telegram", "query").is_admin
    assert gate.set_admin(identifier, False).is_admin is False
    gate.delete_binding(identifier)
    assert gate.get_binding("telegram", "query") is None
    assert len(gate.list_bindings()) == 2


def test_rebinding_preserves_permissions_unless_explicit_and_removes_placeholder(env):
    factory, gate, _, _, _, _ = env
    code = gate.generate_binding_code("telegram", "new-admin")
    granted = gate.consume_binding_code(code, "telegram", "new-admin", "chat", is_admin=True)
    assert granted.is_admin
    code = gate.generate_binding_code("telegram", "new-admin")
    unchanged = gate.consume_binding_code(code, "telegram", "new-admin", "chat")
    assert unchanged.id == granted.id and unchanged.is_admin
    code = gate.generate_binding_code("telegram", "new-admin")
    revoked = gate.consume_binding_code(code, "telegram", "new-admin", "chat", is_admin=False)
    assert revoked.id == granted.id and not revoked.is_admin
    with factory() as session:
        rows = session.exec(select(BotBindingModel).where(BotBindingModel.user_id == "new-admin")).all()
        assert len(rows) == 1 and rows[0].binding_code is None


@pytest.mark.parametrize("method,args", [("set_admin", (True,)), ("set_enabled", (False,)), ("delete_binding", ())])
def test_binding_management_rejects_missing_and_pending_identity(env, method, args):
    factory, gate, _, _, _, _ = env
    code = gate.generate_binding_code("feishu", "pending")
    with factory() as session:
        identifier = session.exec(select(BotBindingModel).where(BotBindingModel.binding_code == code)).one().id
    for missing in (identifier, 99999):
        with pytest.raises(LookupError) as error:
            getattr(gate, method)(missing, *args)
        assert code not in str(error.value)


async def test_permission_changes_immediately_control_bot_mutations(env):
    gate = env[1]
    identifier = next(row["id"] for row in gate.list_bindings() if row["user_id"] == "query")
    gate.set_admin(identifier, True)
    assert "签到成功" in await call(env, "/签到", user="query", platform="telegram", mid="granted")
    gate.set_admin(identifier, False)
    assert "仅管理员" in await call(env, "/暂停 1", user="query", platform="telegram", mid="revoked")
    gate.set_enabled(identifier, False)
    assert await call(env, "/状态", user="query", platform="telegram", mid="disabled") is None
    gate.delete_binding(identifier)
    assert await call(env, "/帮助", user="query", platform="telegram", mid="deleted") is None


async def test_router_restart_dedups_completed_and_abandoned_messages(env):
    from checkin_app.infra.models import BotMessageModel
    first = env[2]
    assert await first.handle("feishu", "admin", "chat", "/签到 1", "restart")
    restarted = CommandRouter(env[3], env[4], first.site_service, env[1])
    assert await restarted.handle("feishu", "admin", "chat", "/签到 1", "restart") is None
    with env[0]() as session:
        session.add(BotMessageModel(platform="feishu", chat_id="chat", message_id="crashed", status="processing"))
        session.commit()
    assert await restarted.handle("feishu", "admin", "chat", "/签到 1", "crashed") is None
    env[4].trigger_checkin.assert_awaited_once()
    with env[0]() as session:
        assert session.exec(select(BotMessageModel).where(BotMessageModel.message_id == "restart")).one().status == "completed"


async def test_separate_routers_threads_atomically_reserve_one_message(env):
    first = env[2]
    second = CommandRouter(env[3], env[4], first.site_service, env[1])
    def handle(router):
        return asyncio.run(router.handle("feishu", "admin", "chat", "/签到 1", "parallel"))
    results = await asyncio.gather(asyncio.to_thread(handle, first), asyncio.to_thread(handle, second))
    assert sum(r is not None for r in results) == 1
    env[4].trigger_checkin.assert_awaited_once()
