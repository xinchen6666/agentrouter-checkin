"""Offline safety and accounting checks for read-only ledger repair."""
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

import httpx
import pytest
from sqlmodel import Session, select

from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox

_spec = importlib.util.spec_from_file_location('reward_repair', Path(__file__).parents[1] / 'scripts' / 'reconcile_agentrouter_rewards.py')
repair = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repair)
NOW = datetime(2026, 12, 2, 3, tzinfo=UTC)


@pytest.fixture
def repair_db(tmp_path):
    path = tmp_path / 'repair.db'
    key = tmp_path / 'repair.key'
    box = SecretBox(key)
    engine = init_db(create_db_engine(path))
    with Session(engine) as session:
        site = session.exec(select(SiteModel).where(SiteModel.key == 'agentrouter')).one()
        raw = {'auth_type': 'session', 'session': {'cookies': {'session': 'test-session'}, 'api_user': '7', 'verified': True}}
        account = AccountModel(name='fixture', site_id=site.id, site_key=site.key, api_user='7', secret_cipher=box.encrypt(raw))
        session.add(account)
        session.commit()
        for _ in range(2):
            session.add(RunLogModel(account_id=account.id, site_key=site.key, status='already', reward=0, evidence={'reward_confirmed': None}, business_date='2026-12-02', started_at=NOW))
        session.commit()
    yield path, key
    engine.dispose()


def install_transport(monkeypatch, *, identity=7, redirect=False):
    calls = []
    def handler(request):
        calls.append((request.method, request.url.path, dict(request.url.params)))
        assert request.method == 'GET'
        if request.url.path == '/api/user/self':
            if redirect:
                return httpx.Response(302, headers={'location': '/api/user/logout'})
            return httpx.Response(200, json={'success': True, 'data': {'id': identity}})
        assert request.url.path == '/api/log/self'
        assert request.url.params['page_size'] == '100'
        return httpx.Response(200, json={'success': True, 'data': {'items': [{'id': 12, 'user_id': 7, 'created_at': NOW.timestamp(), 'type': 4, 'quota': 0, 'content': '每日签到成功，增加额度 ＄25.000000 额度'}]}})
    original = repair.ReadOnlyLedgerClient
    class TestReader(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, transport=httpx.MockTransport(handler), **kwargs)
    monkeypatch.setattr(repair, 'ReadOnlyLedgerClient', TestReader)
    return calls


async def test_dry_run_then_atomic_repair_adds_no_runs_or_notifications(repair_db, monkeypatch):
    path, key = repair_db
    calls = install_transport(monkeypatch)
    plan = await repair.collect_plan(path, key)
    assert len(plan['repairs']) == 1 and plan['repairs'][0]['reward'] == 25
    assert calls == [('GET', '/api/user/self', {}), ('GET', '/api/log/self', {'type': '4', 'p': '1', 'page_size': '100'}), ('GET', '/api/log/self', {'type': '0', 'p': '1', 'page_size': '100'})]
    with sqlite3.connect(path) as con:
        assert con.execute('SELECT sum(reward) FROM run_logs').fetchone()[0] == 0
        old_account = con.execute('SELECT * FROM accounts').fetchone()
    result = repair.apply_plan(path, plan)
    assert result['updated_days'] == 1 and result['credited_reward'] == 25
    assert result['new_runs'] == result['notifications_queued'] == 0
    with sqlite3.connect(path) as con:
        assert con.execute('SELECT count(*),sum(reward) FROM run_logs').fetchone() == (2, 25)
        assert con.execute('SELECT count(*) FROM notification_outbox').fetchone()[0] == 0
        assert con.execute('SELECT * FROM accounts').fetchone() == old_account
        evidence = json.loads(con.execute('SELECT evidence FROM run_logs ORDER BY id DESC LIMIT 1').fetchone()[0])
        assert evidence['reward_confirmed'] == 25
        assert evidence['extra']['reward_reconciliation']['previous_reward_confirmed'] is None
    with pytest.raises(ValueError, match='Run evidence changed'):
        repair.apply_plan(path, plan)
    second = await repair.collect_plan(path, key)
    assert not second['repairs'] and second['accounts'][0]['result'] == 'nothing_to_repair'


@pytest.mark.parametrize('identity,redirect', [(8, False), (7, True)])
async def test_identity_mismatch_or_redirect_stops_without_login(repair_db, monkeypatch, identity, redirect):
    calls = install_transport(monkeypatch, identity=identity, redirect=redirect)
    plan = await repair.collect_plan(*repair_db)
    assert not plan['repairs']
    assert [item[1] for item in calls] == ['/api/user/self']


@pytest.mark.parametrize('change', ['credentials', 'claim', 'evidence', 'credited', 'session', 'site'])
async def test_concurrent_changes_reject_repair(repair_db, monkeypatch, change):
    install_transport(monkeypatch)
    plan = await repair.collect_plan(*repair_db)
    path = repair_db[0]
    with sqlite3.connect(path) as con:
        if change == 'credentials':
            con.execute('UPDATE accounts SET credential_version=2')
        elif change == 'claim':
            con.execute("UPDATE accounts SET claim_token='owner'")
        elif change == 'evidence':
            con.execute("UPDATE run_logs SET evidence='{}' WHERE id=1")
        elif change == 'session':
            con.execute("UPDATE accounts SET secret_cipher=X'00'")
        elif change == 'site':
            con.execute("UPDATE sites SET timezone='UTC' WHERE key='agentrouter'")
        else:
            con.execute("UPDATE run_logs SET reward=25 WHERE id=1")
    with pytest.raises(ValueError):
        repair.apply_plan(path, plan)
    with sqlite3.connect(path) as con:
        assert con.execute('SELECT reward FROM run_logs WHERE id=2').fetchone()[0] == 0


async def test_changed_identity_is_not_reconciled_using_current_session(repair_db, monkeypatch):
    calls = install_transport(monkeypatch)
    with sqlite3.connect(repair_db[0]) as con:
        con.execute('UPDATE accounts SET credential_version=2')
    plan = await repair.collect_plan(*repair_db)
    assert not plan['repairs'] and not calls


async def test_read_only_transport_rejects_all_write_and_side_effect_routes(repair_db):
    from checkin_app.providers.types import BUILTIN_SITES
    async with repair.ReadOnlyLedgerClient(BUILTIN_SITES['agentrouter'], transport=httpx.MockTransport(lambda request: pytest.fail('network must not be called'))) as client:
        for method, path in [('POST', '/api/log/self'), ('GET', '/api/user/login'), ('GET', '/api/user/logout'), ('GET', '/api/oauth/github'), ('POST', '/api/user/sign_in')]:
            with pytest.raises(ValueError, match='Only identity and ledger GET'):
                await client.request(method, path)
