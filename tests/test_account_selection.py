"""Selected-only mutations against a private SQLite DB and a stub runner provider."""
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.selection import MAX_SELECTED, parse_selection
from checkin_app.infra.batches import BatchRunModel
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from test_web_frontend import Elements
from test_web_routes import PRIVATE, add, post, web  # noqa: F401


TRIGGER = '/accounts/selected/trigger'
PAUSE = '/accounts/selected/pause'
RESUME = '/accounts/selected/resume'


def tokens(web):
    page = web.client.get('/accounts')
    assert page.status_code == 200 and PRIVATE not in page.text
    inputs = Elements(page.text).select('input', name='selected')
    assert all('hidden' in field and 'checked' not in field and field['type'] == 'checkbox' for field in inputs)
    return [field['value'] for field in inputs]


def test_selected_receipt_includes_exact_targets_deduplicates_and_keeps_skips(web):
    first, untouched, paused, held = add(web), add(web), add(web, enabled=False), add(web)
    with web.factory() as session:
        session.get(AccountModel, held['id']).manual_hold = True
        session.commit()
    one, two, three, four = tokens(web)
    key = uuid4().hex
    data = {'selected': [four, one, three], 'request_id': key}
    response = post(web, TRIGGER, data)
    assert response.status_code == 202 and '已受理所选 3 个账号' in response.text
    location = response.headers['location']
    batch = web.client.portal.call(web.checkins.wait_batch, location.split('/')[-1])
    assert batch['completed'] == batch['total'] == 3
    assert batch['counts'] == {'success': 1, 'manual_hold': 1, 'disabled': 1}
    assert [item['account_id'] for item in batch['items']] == [first['id'], paused['id'], held['id']]
    assert web.accounts.get_account(untouched['id'])['latest_run'] is None
    assert web.provider.await_count == 1
    with web.factory() as session:
        scope = session.exec(select(BatchRunModel)).one().scope
        assert key not in str(scope) and one not in str(scope) and PRIVATE not in str(scope)
        assert session.exec(select(RunLogModel.account_id)).all() == [first['id']]
    for path in ('/batches', location + '/detail'):
        page = web.client.get(path)
        assert '所选 3 个账号' in page.text and '全部可执行账号' not in page.text
        assert '账号已暂停' in page.text and '人工暂停' in page.text
        assert all(value not in page.text for value in (one, PRIVATE, key, scope['selection']))
    # Retry after deletion: never re-resolve the old scope against live rows.
    web.accounts.delete_account(first['id'])
    repeated = post(web, TRIGGER, {'selected': [one, three, four], 'request_id': key})
    assert repeated.headers['location'] == location
    for url, body in ((TRIGGER, {'selected': [two]}), ('/accounts/trigger-all', {}), ('/accounts/2/trigger', {})):
        rejected = post(web, url, {'request_id': key, **body})
        assert rejected.status_code == 422 and '其他请求' in rejected.text
    assert len(web.checkins.list_batches()) == 1 and web.provider.await_count == 1


def test_selected_all_skipped_create_terminal_receipt_without_runner(web):
    add(web)
    with web.factory() as session:
        session.exec(select(SiteModel).where(SiteModel.key == 'agentrouter')).one().enabled = False
        session.commit()
    response = post(web, TRIGGER, {'selected': tokens(web), 'request_id': uuid4().hex})
    assert response.status_code == 200 and '站点已停用' in response.text and 'every 2s' not in response.text
    snapshot = web.checkins.list_batches()[0]
    assert snapshot['counts'] == {'site_disabled': 1} and snapshot['completed'] == 1
    assert not web.checkins._batches._tasks and web.provider.await_count == 0


def test_pause_resume_keeps_manual_holds_and_other_state_and_view_scope(web):
    first, held, other = add(web), add(web, enabled=False), add(web)
    with web.factory() as session:
        row = session.get(AccountModel, held['id'])
        row.manual_hold, row.consecutive_failures = True, 4
        session.commit()
    one, two, three = tokens(web)
    paused = post(web, PAUSE + '?site_key=agentrouter&today=not_run', {'selected': [two, one]})
    assert paused.status_code == 200 and '已暂停 1 个账号' in paused.text
    assert 'id="account-row-1"' in paused.text and '<html' not in paused.text
    web.account_spy.list_accounts.assert_called_with(site_key='agentrouter', today='not_run')
    assert [a['enabled'] for a in web.accounts.list_accounts()] == [False, False, True]
    # One stale token rejects the entire resume, including the unchanged hold.
    assert post(web, RESUME, {'selected': [one, two]}).status_code == 422
    assert not web.accounts.get_account(held['id'])['enabled']
    current = tokens(web)
    resumed = post(web, RESUME, {'selected': current[:2]})
    assert resumed.status_code == 200 and '2 个账号恢复' in resumed.text and '单独解除' in resumed.text
    result = web.accounts.get_account(held['id'])
    assert result['enabled'] and result['manual_hold'] and result['consecutive_failures'] == 4
    assert result['next_run_at'] == held['next_run_at']
    assert web.accounts.get_account(first['id'])['next_run_at'] == first['next_run_at']
    assert web.accounts.get_account(other['id'])['selection_token'] == three
    assert web.provider.await_count == 0 and not web.checkins.list_batches()


@pytest.mark.parametrize('change', ['deleted', 'reused', 'credentials', 'site', 'pause_resume'])
def test_stale_selection_rejects_whole_mutation_and_checkin_even_with_frozen_clock(web, change):
    web.accounts.clock = lambda: datetime(2026, 5, 1, tzinfo=UTC)
    add(web)
    target = add(web)
    original = tokens(web)
    if change in ('deleted', 'reused'):
        web.accounts.delete_account(target['id'])
        if change == 'reused':
            replacement = add(web)
            assert replacement['id'] == target['id'] and replacement['selection_token'] != original[1]
    elif change == 'credentials':
        web.accounts.set_credentials(target['id'], {'auth_type': 'access_token', 'access_token': PRIVATE})
    elif change == 'site':
        web.sites.update_site_runtime('agentrouter', {'enabled': False})
    else:
        web.accounts.pause(target['id'])
        web.accounts.resume(target['id'])
    for url in (PAUSE, TRIGGER):
        response = post(web, url, {'selected': original, 'request_id': uuid4().hex})
        assert response.status_code == 422 and '已变化' in response.text and PRIVATE not in response.text
    assert all(account['enabled'] for account in web.accounts.list_accounts())
    assert web.provider.await_count == 0 and not web.checkins.list_batches()


def test_missing_duplicate_malformed_oversized_or_mixed_scope_never_runs_all(web):
    add(web)
    one, = tokens(web)
    for bad in ([], [''], [one, one], [one, PRIVATE], ['-1:' + '0' * 64], ['01:' + 'f' * 64],
                ['9223372036854775808:' + 'a' * 64], [one, '2:' + 'a' * 64],
                [f'{i + 1}:' + '0' * 64 for i in range(MAX_SELECTED + 1)]):
        for path in (TRIGGER, PAUSE):
            response = post(web, path, {'selected': bad, 'request_id': uuid4().hex})
            assert response.status_code == 422 and PRIVATE not in response.text
    for path in ('/accounts/selected/delete', '/accounts/selected/clear-hold'):
        assert post(web, path, {'selected': [one]}).status_code == 422
    for key in ('', 'short', '!' * 32):
        assert post(web, TRIGGER, {'selected': [one], 'request_id': key}).status_code == 422
    with pytest.raises(SafeUserError):
        parse_selection([None])
    with pytest.raises(ValueError):
        web.client.portal.call(lambda: web.checkins.submit_batch(selection=[one], site_key='agentrouter'))
    assert web.accounts.get_account(1)['enabled'] and web.provider.await_count == 0 and not web.checkins.list_batches()


@pytest.mark.parametrize('path', [PAUSE, RESUME, TRIGGER])
def test_authorization_csrf_and_origin_protect_selection(web, path):
    add(web)
    body = {'selected': tokens(web), 'request_id': uuid4().hex}
    assert post(web, path, body, **{'X-Admin-Token': 'wrong'}).status_code == 401
    assert web.client.post(path, data=body).status_code == 403
    assert post(web, path, body, Origin='https://other.invalid').status_code == 403
    assert not web.account_spy.set_selected_enabled.called and not web.checkin_spy.submit_batch.called
    assert web.client.get(path).status_code == 405


def test_at_limit_one_query_no_credentials_and_atomic_rollback(web):
    with web.factory() as session:
        engine = session.get_bind()
        for i in range(MAX_SELECTED):
            session.add(AccountModel(name=f'legacy-{i}', site_key='agentrouter', secret_cipher=b'not-decryptable'))
        session.commit()
    selection = [a['selection_token'] for a in web.accounts.list_accounts()]
    statements = []
    def observe(conn, cursor, statement, *args):
        statements.append(statement.lower())
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        assert web.accounts.set_selected_enabled(selection, enabled=False) == MAX_SELECTED
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert sum(sql.startswith('select') for sql in statements) == 1
    assert not any('secret_cipher' in sql or 'proxy_cipher' in sql for sql in statements)
    selection = [a['selection_token'] for a in web.accounts.list_accounts()]
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER deny_last BEFORE UPDATE ON accounts WHEN NEW.id=100 "
                             "BEGIN SELECT RAISE(ABORT, 'private-test-db-error'); END")
    response = post(web, RESUME, {'selected': selection})
    assert response.status_code == 503 and 'private-test-db-error' not in response.text
    assert not any(a['enabled'] for a in web.accounts.list_accounts())


def test_global_plan_resolves_legacy_site_keys_without_per_row_reads_or_secrets(web):
    with web.factory() as session:
        engine = session.get_bind()
        for i in range(50):
            session.add(AccountModel(name=str(i), site_key='agentrouter', enabled=i != 0,
                                     manual_hold=i == 1, secret_cipher=b'not-read'))
        session.commit()
    statements = []

    def observe(conn, cursor, statement, *args):
        statements.append(statement.lower())

    event.listen(engine, 'before_cursor_execute', observe)
    try:
        with web.factory() as session:
            targets = web.checkins._batches._targets(session, {'account_id': None, 'site_key': None})
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert targets == [(i, 'agentrouter') for i in range(3, 51)]
    assert len(statements) == 1 and 'cipher' not in statements[0]
    web.provider.assert_not_called()


def test_v5_upgrade_assigns_distinct_stable_revisions_without_reencrypting(tmp_path):
    engine = init_db(create_db_engine(tmp_path / 'previous.db'))
    try:
        with Session(engine) as session:
            for _ in range(2):
                session.add(AccountModel(name='legacy', site_key='agentrouter', secret_cipher=b'original'))
            session.commit()
        with engine.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE accounts DROP COLUMN selection_revision')
            conn.exec_driver_sql("UPDATE app_settings SET value='5' WHERE key='schema_version'")
        versions = []
        for _ in range(2):
            init_db(engine)
            with Session(engine) as session:
                rows = session.exec(select(AccountModel).order_by(AccountModel.id)).all()
                assert all(a.secret_cipher == b'original' and a.credential_version == 1 for a in rows)
                versions.append([a.selection_revision for a in rows])
        assert versions[0] == versions[1] and len(set(versions[0])) == 2 and all(versions[0])
    finally:
        engine.dispose()
