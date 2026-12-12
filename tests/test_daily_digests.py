"""Opt-in digest delivery: real WAL + fake clock + offline senders only."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event, inspect
from sqlmodel import Session, select

from checkin_app.core import digests
from checkin_app.core.notifications import NotificationService
from checkin_app.core.queries import aggregate_stats, daily_snapshot
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import (AccountModel, DailyDigestModel, NotificationOutboxModel,
                                      NotifyChannelModel, RunLogModel, SiteModel)
from checkin_app.infra.secrets import SecretBox
from checkin_app.notify.dispatcher import NotificationDispatcher
from checkin_app.notify.formatter import format_notification


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / 'daily.db'))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / 'test.key')
    state = SimpleNamespace(engine=engine, factory=factory, now=datetime(2026, 12, 12, 12, 59, tzinfo=UTC))
    clock = lambda: state.now
    state.service = NotificationService(factory, box, clock=clock)
    state.sender = SimpleNamespace(sendMessage=AsyncMock(), send_text=AsyncMock(), send_card=AsyncMock())
    state.dispatch = lambda: NotificationDispatcher(factory, box, clock=clock, sender_factory=lambda c, s: state.sender)
    state.channel = lambda **kw: state.service.create_channel(kind='telegram', token='not-for-output', chat_id='123', **kw)
    yield state
    engine.dispose()


def records(env):
    with env.factory() as s:
        return s.exec(select(DailyDigestModel).order_by(DailyDigestModel.id)).all()


def add_run(s, account, now, status='success', amount=None, **kw):
    run = RunLogModel(account_id=account.id, site_key=kw.pop('site', account.site_key), started_at=now,
                      status=status, message='sensitive-message', traces=[{'cookie': 'sensitive-trace'}],
                      evidence={'reward_confirmed': amount}, reward=amount or 0, **kw)
    s.add(run)
    s.flush()
    return run


def account(s, site='agentrouter', **kw):
    a = AccountModel(name='sensitive-name', site_key=site, secret_cipher=b'unused', note='sensitive-note', **kw)
    s.add(a)
    s.flush()
    return a


async def test_same_day_reservation_and_empty_report_no_side_effects(env, monkeypatch):
    dispatcher = env.dispatch()
    env.channel()
    spy = Mock(wraps=daily_snapshot)
    monkeypatch.setattr(digests, 'daily_snapshot', spy)
    assert await dispatcher.tick() == 0
    env.channel(daily_mode='only', enabled=False)
    target = env.channel(daily_mode='extra', strategy='fail_only')
    assert await dispatcher.tick() == 0
    spy.assert_not_called()
    env.now += timedelta(minutes=1)
    assert await dispatcher.tick() == 1
    text = env.sender.sendMessage.await_args.args[1]
    assert '每日签到汇总' in text and '成功率 —' in text and '暂无记录' in text
    assert '2026-12-12 21:00' in text and '$0.00' not in text
    assert len(records(env)) == 1 and records(env)[0].channel_id == target['id']
    assert records(env)[0].status == 'sent'
    await dispatcher.stop()
    again = env.dispatch()
    assert await again.tick() == 0
    env.service.update_channel(target['id'], daily_time='21:01')
    env.now += timedelta(minutes=2)
    assert await again.tick() == 0
    assert spy.call_count == 1
    env.now += timedelta(days=3)
    assert await again.tick() == 1
    assert [row.report_day for row in records(env)] == ['2026-12-12', '2026-12-15']
    with env.factory() as s:
        for model in (RunLogModel, AccountModel, NotificationOutboxModel):
            assert not s.exec(select(model)).all()
    assert env.service.get_delivery_summary()['sent'] == 1


async def test_daily_only_suppresses_individual_and_one_snapshot_serves_all_targets(env, monkeypatch):
    tg = env.channel(daily_mode='only')
    app = env.service.create_channel(kind='feishu_app', app_id='cli_test', app_secret='fake', chat_id='oc_test',
                                     strategy='on_change', daily_mode='extra', message_type='interactive')
    hook = env.service.create_channel(kind='feishu_hook', daily_mode='extra',
                                     webhook_url='https://open.feishu.cn/open-apis/bot/v2/hook/offline')
    with env.factory() as s:
        run = add_run(s, account(s), env.now, 'failed')
        s.add(NotificationOutboxModel(run_id=run.id, payload={'status': 'failed'}, created_at=env.now))
        s.commit()
    dispatcher = env.dispatch()
    assert await dispatcher.tick() == 1
    env.sender.sendMessage.assert_not_awaited()
    env.sender.send_card.assert_not_awaited()
    assert '签到失败' in env.sender.send_text.await_args.args[0]
    spy = Mock(wraps=daily_snapshot)
    monkeypatch.setattr(digests, 'daily_snapshot', spy)
    env.now += timedelta(minutes=3)
    assert await dispatcher.tick() == 3
    assert spy.call_count == 1
    sent = env.sender.sendMessage.await_args.args[1]
    assert '#1 失败' in sent and '确认奖励：待确认' in sent and 'sensitive' not in sent
    assert env.sender.send_text.await_args.args[0] == sent
    card = env.sender.send_card.await_args.kwargs['card']
    assert '每日签到汇总' in card['header']['title']['content']
    assert card['elements'][0]['text']['content'] == sent
    rows = records(env)
    assert {r.channel_id for r in rows} == {target['id'] for target in (app, hook, tg)}
    assert all('sensitive' not in repr(r.payload) for r in rows)
    assert env.service.get_delivery_summary()['sent'] == 4
    assert env.service.get_channel(tg['id'])['delivery']['sent'] == 1
    # Duplicate scheduling races cannot insert a second copy or reset retry state.
    with env.factory() as s:
        versions = {c.id: c.config['daily_revision'] for c in s.exec(select(NotifyChannelModel))}
    digests.enqueue(env.factory, env.now, versions)
    assert await dispatcher.tick() == 0 and len(records(env)) == 3


def test_current_site_latest_results_ledger_and_index_coverage(env):
    now = datetime(2026, 12, 12, 16, 10, tzinfo=UTC)
    with env.factory() as s:
        s.exec(select(SiteModel).where(SiteModel.key == 'anyrouter')).one().timezone = 'UTC'
        first = account(s, enabled=False)
        add_run(s, first, now, 'failed', business_date='2026-12-13')
        add_run(s, first, now, 'success', 3, business_date='2026-12-13')
        add_run(s, first, now, 'already', 0, business_date='')
        add_run(s, account(s, 'anyrouter'), now, 'success', 0)
        add_run(s, account(s), now, 'unverified')
        add_run(s, account(s), now, 'manual_required', business_date='')
        add_run(s, account(s), now, 'failed', provider_started_at=now - timedelta(hours=1))
        add_run(s, account(s), now, 'success', 4, site='anyrouter')  # prior site, not a current state
        add_run(s, account(s), now, 'success', 55, business_date='2026-12-12')
        s.commit()
        stats = aggregate_stats(s, now)
        calls = []
        def capture(conn, cursor, sql, params, context, many):
            calls.append((sql, params))
        event.listen(env.engine, 'before_cursor_execute', capture)
        try:
            digest = daily_snapshot(s, now)
        finally:
            event.remove(env.engine, 'before_cursor_execute', capture)
        assert len(calls) == 2
        for key in ('total_accounts', 'not_run', 'run_count', 'success', 'failed', 'unverified', 'manual_required',
                    'reward', 'reward_unknown', 'reward_known'):
            assert digest[key] == stats[key], key
        assert digest['success'] == 2 and digest['not_run'] == 3 and digest['reward'] == 7
        assert digest['attention'] == [{'id': 3, 'status': 'unverified'}, {'id': 4, 'status': 'manual_required'}]
        sql, params = calls[1]
        plan = '\n'.join(row[3] for row in s.connection().exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params))
        assert plan.count('ix_runs_site_day_account') == 3 and 'SCAN run_logs' not in plan, plan
        assert 'traces' not in sql and 'secret_cipher' not in sql
        text = format_notification({'trigger': 'digest', **digest})['content']['text']
        assert '$7.00' in text and '成功率 50.0%' in text


async def test_session_warnings_only_in_opted_in_digest_no_run_required(env):
    env.channel()
    env.channel(daily_mode='only')
    with env.factory() as s:
        account(s, session_expires_at=env.now + timedelta(minutes=1), enabled=False)
        account(s, session_expires_at=env.now + timedelta(days=7, minutes=1))
        account(s, session_expires_at=env.now + timedelta(days=7, minutes=2))
        account(s, auth_type='password', session_expires_at=env.now)
        account(s)
        s.commit()
    env.now += timedelta(minutes=1)
    dispatcher = env.dispatch()
    assert await dispatcher.tick() == 1
    assert await dispatcher.tick() == 0
    payload = records(env)[0].payload
    assert payload['session_expired'] == payload['session_expiring'] == 1
    assert payload['attention'] == [] and payload['not_run'] == 5
    text = env.sender.sendMessage.await_args.args[1]
    assert '已到期 1 个，7 天内到期 1 个' in text
    assert 'sensitive' not in str(payload) + text and 'session_expires_at' not in str(payload)
    assert 'Session 提醒' not in format_notification({'trigger': 'digest'})['content']['text']
    await dispatcher.stop()


async def test_retry_after_restart_keeps_original_payload_and_stops_after_success(env, caplog):
    target = env.channel(daily_mode='extra')
    with env.factory() as s:
        add_run(s, account(s), env.now, amount=0)
        s.commit()
    env.now += timedelta(minutes=2)
    dispatcher = env.dispatch()
    env.sender.sendMessage.side_effect = RuntimeError('private-delivery-token')
    assert await dispatcher.tick() == 1
    pending = records(env)[0]
    assert pending.status == 'pending' and pending.retry_count == 1
    assert 'private-delivery-token' not in caplog.text + repr(pending)
    assert env.service.get_channel(target['id'])['delivery']['pending'] == 1
    original = env.sender.sendMessage.await_args.args[1]
    assert '确认奖励：$0.00' in original
    await dispatcher.stop()
    with env.factory() as s:
        add_run(s, account(s), env.now, amount=7)
        s.commit()
    env.sender.sendMessage.side_effect = None
    dispatcher = env.dispatch()
    assert await dispatcher.tick() == 0
    env.now += timedelta(minutes=1)
    assert await dispatcher.tick() == 1
    assert env.sender.sendMessage.await_args.args[1] == original
    assert await dispatcher.tick() == 0 and records(env)[0].status == 'sent'
    assert len(records(env)) == 1 and env.service.get_delivery_summary()['sent'] == 1


@pytest.mark.parametrize('change', ['off', 'disable', 'retarget', 'delete'])
async def test_disable_delete_or_retarget_stops_pending_retry(env, change):
    target = env.channel(daily_mode='only')
    env.now += timedelta(minutes=1)
    dispatcher = env.dispatch()
    env.sender.sendMessage.side_effect = RuntimeError('offline')
    await dispatcher.tick()
    cid = target['id']
    if change == 'delete':
        env.service.delete_channel(cid)
        assert env.channel()['id'] == cid
        assert records(env)[0].channel_id is None and records(env)[0].last_error == 'channel_deleted'
    else:
        if change == 'retarget':
            env.service.update_channel(cid, chat_id='987')
        else:
            env.service.update_channel(cid, **({'enabled': False} if change == 'disable' else {'daily_mode': 'off'}))
            env.service.update_channel(cid, enabled=True, daily_mode='extra')
        assert records(env)[0].last_error == 'policy_suppressed'
    env.now += timedelta(minutes=2)
    assert await dispatcher.tick() == 0
    assert env.sender.sendMessage.await_count == 1


async def test_enabling_after_time_waits_until_tomorrow_and_very_old_pending_expires(env):
    target = env.channel(daily_mode='only', daily_time='20:58')
    dispatcher = env.dispatch()
    assert await dispatcher.tick() == 0
    env.now += timedelta(days=1)
    env.sender.sendMessage.side_effect = RuntimeError('offline')
    assert await dispatcher.tick() == 1
    env.now += timedelta(days=2)
    env.sender.sendMessage.side_effect = None
    await dispatcher.tick()
    assert env.sender.sendMessage.await_count == 2
    old, today = records(env)
    assert old.last_error == 'digest_expired' and old.status == 'failed' and old.channel_id == target['id']
    assert today.status == 'sent' and today.report_day == '2026-12-15'


async def test_retry_does_not_cross_shanghai_midnight(env):
    env.channel(daily_mode='only', daily_time='23:59')
    env.now = env.now.replace(hour=15)
    dispatcher = env.dispatch()
    env.sender.sendMessage.side_effect = RuntimeError('offline')
    assert await dispatcher.tick() == 1
    env.now += timedelta(minutes=1)
    await dispatcher.tick()
    assert records(env)[0].last_error == 'digest_expired'
    env.sender.sendMessage.assert_awaited_once()


async def test_recheck_channel_version_after_snapshot_and_before_insert(env, monkeypatch):
    channel = env.channel(daily_mode='only')
    env.now += timedelta(minutes=1)
    dispatcher = env.dispatch()

    def edit_during_read(session, now):
        payload = daily_snapshot(session, now)
        env.service.update_channel(channel['id'], token='rotated')
        with env.factory() as other:
            add_run(other, account(other), now, amount=4)
            other.commit()
        return payload

    with monkeypatch.context() as patch:
        patch.setattr(digests, 'daily_snapshot', edit_during_read)
        assert await dispatcher.tick() == 0
        assert not records(env)
    assert await dispatcher.tick() == 1
    assert '确认奖励：$4.00' in env.sender.sendMessage.await_args.args[1]


@pytest.mark.parametrize('failure', ['aggregate', 'queue'])
async def test_daily_error_cannot_starve_individual_notifications(env, monkeypatch, caplog, failure):
    env.channel(daily_mode='extra')
    env.now += timedelta(minutes=1)
    with env.factory() as s:
        run = add_run(s, account(s), env.now, 'failed')
        s.add(NotificationOutboxModel(run_id=run.id, payload={'status': 'failed'}))
        s.commit()
    dispatcher = env.dispatch()
    if failure == 'aggregate':
        monkeypatch.setattr(digests, 'daily_snapshot', Mock(side_effect=ValueError('sensitive-message')))
    else:
        original = dispatcher._send_pending

        async def fail_daily(model):
            if model is DailyDigestModel:
                raise ValueError('sensitive-message')
            return await original(model)
        monkeypatch.setattr(dispatcher, '_send_pending', fail_daily)
    assert await dispatcher.tick() == 1
    assert '签到失败' in env.sender.sendMessage.await_args.args[1] and 'sensitive-message' not in caplog.text


async def test_pending_individual_suppressed_in_only_mode_but_explicit_test_still_works(env):
    channel = env.channel()
    with env.factory() as s:
        run = add_run(s, account(s), env.now, 'failed')
        s.add(NotificationOutboxModel(run_id=run.id, channel_id=channel['id'], payload={'status': 'failed'}))
        s.commit()
    env.service.update_channel(channel['id'], daily_mode='only', daily_time='23:00')
    assert env.service.update_channel(channel['id'], name='renamed')['daily_time'] == '23:00'
    dispatcher = env.dispatch()
    assert await dispatcher.tick() == 1
    env.sender.sendMessage.assert_not_awaited()
    assert env.service.get_delivery_summary()['suppressed'] == 1
    await dispatcher.test_channel(channel['id'])
    env.sender.sendMessage.assert_awaited_once()
    assert '通知渠道测试' in env.sender.sendMessage.await_args.args[1] and not records(env)


def test_daily_report_limits_attention_and_distinguishes_corrected_reward(env):
    with env.factory() as s:
        a = account(s)
        add_run(s, a, env.now, 'success')
        add_run(s, a, env.now, 'already', amount=2)
        add_run(s, a, env.now, 'failed')
        for _ in range(9):
            add_run(s, account(s), env.now, 'failed')
        s.commit()
        payload = daily_snapshot(s, env.now)
    assert payload['failed'] == 10 and payload['reward_known'] == 1 and payload['reward_unknown'] == 9
    assert len(payload['attention']) == 8
    text = format_notification({'trigger': 'digest', **payload})['content']['text']
    assert '另有 2 个' in text and '#9' not in text and '$2.00' in text and 'sensitive' not in text


def test_v4_upgrade_preserves_real_outbox_and_credentials(env):
    target = env.channel()
    with env.factory() as s:
        run = add_run(s, account(s), env.now)
        s.add(NotificationOutboxModel(channel_id=target['id'], run_id=run.id, payload={'status': 'success'}))
        s.commit()
        ciphertext = s.get(NotifyChannelModel, target['id']).secret_cipher
    with env.engine.begin() as c:
        c.exec_driver_sql('DROP TABLE daily_digests')
        c.exec_driver_sql('DROP INDEX ix_batch_runs_recent')
        c.exec_driver_sql("UPDATE app_settings SET value='4' WHERE key='schema_version'")
    init_db(env.engine)
    init_db(env.engine)
    assert inspect(env.engine).has_table('daily_digests')
    with env.factory() as s:
        assert s.get(NotifyChannelModel, target['id']).secret_cipher == ciphertext
        assert s.exec(select(NotificationOutboxModel)).one().payload == {'status': 'success'}
        assert not s.connection().exec_driver_sql('PRAGMA foreign_key_check').all()
    assert env.service.get_channel(target['id'])['daily_mode'] == 'off' and not records(env)
