"""Public labels must not alter check-in state or widen a selected operation."""
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from checkin_app.core.account_labels import normalize_group, normalize_tags
from checkin_app.core.errors import SafeUserError
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel
from test_web_frontend import Elements
from test_web_routes import PRIVATE, add, post, web  # noqa: F401


ORGANIZE = '/accounts/selected/organize'


def selection(web):
    return [a['selection_token'] for a in web.accounts.list_accounts()]


def edit_fields(**changes):
    return {'name': 'demo', 'cron_expr': '0 1 * * *', 'jitter_seconds': '0', 'note': '', **changes}


def test_label_creation_round_trip_clear_legacy_edit_and_version_guard(web):
    group = '研发 & <小组>'
    submitted = edit_fields(site_key='agentrouter', group_name=group, tags=' ＶＩＰ，vip、常用, <测试> ',
                            auth_type='access_token', access_token=PRIVATE)
    created = post(web, '/accounts', submitted)
    assert created.status_code == 200 and PRIVATE not in created.text
    assert '研发 &amp; &lt;小组&gt;' in created.text and '&lt;测试&gt;' in created.text
    assert '<测试>' not in created.text and '<小组>' not in created.text
    first, = web.accounts.list_accounts()
    assert first['group_name'] == group and first['tags'] == ['VIP', '常用', '<测试>']
    editor = web.client.get('/accounts/1/edit', headers={'HX-Request': 'true'})
    fields = {item['name']: item.get('value') for item in Elements(editor.text).select('input') if 'name' in item}
    assert fields['group_name'] == group and fields['tags'] == 'VIP, 常用, <测试>'
    assert fields['expected_selection'] == first['selection_token']
    web.accounts.clock = lambda: datetime(2030, 1, 1, tzinfo=UTC)
    assert post(web, '/accounts/1', edit_fields(note='legacy form')).status_code == 200
    unchanged = web.accounts.get_account(1)
    for key in ('group_name', 'tags', 'next_run_at'):
        assert unchanged[key] == first[key]
    for stale in (fields['expected_selection'], ''):
        refused = post(web, '/accounts/1', edit_fields(expected_selection=stale, tags='', group_name=''))
        assert refused.status_code == 422 and '已变化' in refused.text
    saved = post(web, '/accounts/1', edit_fields(expected_selection=unchanged['selection_token'], group_name='', tags=''))
    assert saved.status_code == 200 and 'data-label-group' not in saved.text and 'data-label-tag' not in saved.text
    current = web.accounts.get_account(1)
    assert current['tags'] == [] and current['group_name'] == ''
    assert current['next_run_at'] == first['next_run_at']
    web.provider.assert_not_called()


def test_organize_routes_do_not_touch_timing_holds_or_unselected_accounts(web):
    add(web, enabled=False, tags='VIP, 账单')
    add(web, tags='海外, vip')
    untouched = add(web, group_name='工作')
    with web.factory() as session:
        session.get(AccountModel, 1).manual_hold = True
        session.commit()
        def protected():
            session.expire_all()
            return [(a.id, a.next_run_at, a.enabled, a.manual_hold, a.secret_cipher, a.credential_version)
                    for a in session.exec(select(AccountModel).order_by(AccountModel.id))]
        before = protected()
        original = selection(web)
        for action, value, group, tags in [
            ('move', '  研发   二组 ', '研发 二组', [['VIP', '账单'], ['海外', 'vip']]),
            ('add_tags', 'VIP，主力', '研发 二组', [['VIP', '账单', '主力'], ['海外', 'vip', '主力']]),
            ('remove_tags', 'vip, 不存在', '研发 二组', [['账单', '主力'], ['海外', '主力']]),
            ('ungroup', '', '', [['账单', '主力'], ['海外', '主力']]),
            ('clear_tags', '', '', [[], []]),
        ]:
            response = post(web, ORGANIZE + '?site_key=agentrouter&today=not_run',
                            {'selected': selection(web)[:2], 'action': action, 'value': value})
            assert response.status_code == 200 and '已整理 2 个账号' in response.text
            web.account_spy.list_accounts.assert_called_with(site_key='agentrouter', today='not_run')
            result = web.accounts.list_accounts()
            assert [a['tags'] for a in result[:2]] == tags and all(a['group_name'] == group for a in result[:2])
            assert result[2] == untouched and protected() == before
        stale = post(web, ORGANIZE, {'selected': [original[0], original[2]], 'action': 'move', 'value': 'A'})
        assert stale.status_code == 422 and web.accounts.get_account(3) == untouched
    assert not web.checkins.list_batches()
    web.provider.assert_not_called()


def test_organize_noop_preserves_version_and_overflow_rolls_back_entire_group(web):
    add(web, tags='one')
    add(web, tags=['one', *map(str, range(7))])
    before = web.accounts.list_accounts()
    selected = selection(web)
    assert web.accounts.organize_selected(selected, action='add_tags', value='ONE') == 0
    failed = post(web, ORGANIZE, {'selected': selected, 'action': 'add_tags', 'value': 'overflow'})
    assert failed.status_code == 422 and '最多 8' in failed.text
    assert web.accounts.list_accounts() == before


@pytest.mark.parametrize('action,value', [('clear_tags', 'one'), ('ungroup', 'one'), ('move', '  '),
                                         ('new', 'x'), ('add_tags', ' ，、'), ('remove_tags', ''),
                                         ('move', 'x' * 33), ('add_tags', 'a' * 25)])
def test_reject_ambiguous_or_invalid_operations(web, action, value):
    first = add(web, group_name='keep', tags='keep')
    response = post(web, ORGANIZE, {'selected': selection(web), 'action': action, 'value': value})
    assert response.status_code == 422 and web.accounts.get_account(1) == first


@pytest.mark.parametrize('bad', ['x\u202ey', 'test\ninvalid', 'a\x00b', 'a\u200d', 'a' * 257, 123, None])
def test_invalid_names_are_not_stored(bad):
    with pytest.raises(SafeUserError):
        normalize_group(bad)
    with pytest.raises(SafeUserError):
        normalize_tags(bad)


def test_authorization_origin_and_csrf_are_required_for_organize(web):
    add(web)
    body = {'selected': selection(web), 'action': 'move', 'value': '组'}
    assert post(web, ORGANIZE, body, **{'X-Admin-Token': 'wrong'}).status_code == 401
    assert web.client.post(ORGANIZE, data=body).status_code == 403
    assert post(web, ORGANIZE, body, Origin='https://other.invalid').status_code == 403
    web.account_spy.organize_selected.assert_not_called()
    assert post(web, ORGANIZE, {**body, 'selected': []}).status_code == 422
    assert post(web, ORGANIZE, {**body, 'selected': body['selected'] * 2}).status_code == 422
    assert web.accounts.get_account(1)['group_name'] == ''


def test_100_account_organize_one_projection_no_credential_load(web):
    with web.factory() as session:
        engine = session.get_bind()
        for i in range(100):
            session.add(AccountModel(name=str(i), site_key='agentrouter', secret_cipher=b'never decrypt'))
        session.commit()
    targets = selection(web)
    statements = []
    def record(conn, cursor, statement, *args):
        statements.append(statement.lower())
    event.listen(engine, 'before_cursor_execute', record)
    try:
        assert web.accounts.organize_selected(targets, action='add_tags', value='VIP') == 100
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    assert sum(sql.startswith('select') for sql in statements) == 1
    assert not any('cipher' in sql for sql in statements)


def test_v6_upgrade_defaults_and_idempotence_keep_existing_rows(tmp_path):
    engine = init_db(create_db_engine(tmp_path / 'v6.db'))
    try:
        with Session(engine) as session:
            session.add(AccountModel(name='legacy', site_key='agentrouter', secret_cipher=b'old', selection_revision='same'))
            session.commit()
        with engine.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE accounts DROP COLUMN group_name')
            conn.exec_driver_sql('ALTER TABLE accounts DROP COLUMN tags')
            conn.exec_driver_sql('DROP TRIGGER IF EXISTS invalidate_site_health')
            conn.exec_driver_sql('DROP TABLE site_health')
            conn.exec_driver_sql("UPDATE app_settings SET value='6' WHERE key='schema_version'")
        init_db(engine)
        with Session(engine) as session:
            row = session.get(AccountModel, 1)
            assert (row.group_name, row.tags) == ('', [])
            row.group_name, row.tags = 'group', ['keep']
            session.commit()
        init_db(engine)
        with Session(engine) as session:
            row = session.get(AccountModel, 1)
            assert (row.group_name, row.tags, row.selection_revision, row.secret_cipher) == ('group', ['keep'], 'same', b'old')
            assert session.connection().exec_driver_sql('SELECT count(*) FROM site_health').scalar_one() == 0
    finally:
        engine.dispose()
