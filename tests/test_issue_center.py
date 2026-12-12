"""Read-only current-state alerts, independent of the run ledger and stats cache."""
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlmodel import select

from checkin_app.core.issues import PAGE_SIZE, expiry_state
from checkin_app.infra.models import AccountModel, SiteModel
from checkin_app.web.timefmt import display_time
from test_web_frontend import Elements
from test_web_routes import PRIVATE, post, web  # noqa: F401

NOW = datetime(2026, 12, 12, 4, tzinfo=UTC)


def add_session(web, seconds=None, **options):
    web.accounts.clock = lambda: NOW
    return web.accounts.create_account(name=options.pop('name', '测试账号'),
        site_key=options.pop('site_key', 'anyrouter'), note='sensitive-note', **options,
        credentials={'auth_type': 'session', 'cookies': {'session': PRIVATE}, 'api_user': 'hidden-api-user',
                     'cookie_attributes': {'session': {} if seconds is None else {'expires': NOW.timestamp() + seconds}}})['id']


@pytest.mark.parametrize('offset,expected', [(-1, 'expired'), (0, 'expired'), (0.000001, 'expiring'),
                                             (604800, 'expiring'), (604800.000001, 'known')])
def test_deadline_inclusive_same_in_utc_and_local_time(web, offset, expected):
    identifier = add_session(web, offset)
    instant = NOW + timedelta(seconds=offset)
    assert expiry_state('session', instant.replace(tzinfo=None), NOW.astimezone(timezone(timedelta(hours=8)))) == expected
    assert web.accounts.get_account(identifier)['session_expiry'] == expected
    report = web.accounts.list_issues()
    assert report['total'] == int(expected != 'known')
    assert report['counts']['expired'] == int(expected == 'expired')
    assert report['counts']['expiring'] == int(expected == 'expiring')
    if report['accounts']:
        assert report['accounts'][0]['session_expiry'] == expected


def test_overlaps_paused_unknown_and_legacy_site_do_not_inflate_counts(web):
    held = add_session(web, -60, name='held')
    soon = add_session(web, 3600, enabled=False, site_key='agentrouter')
    review = add_session(web)
    unknown = add_session(web)
    manual = add_session(web, 12 * 86400)
    with web.factory() as s:
        row = s.get(AccountModel, held)
        row.last_status, row.consecutive_failures, row.manual_hold = 'failed', 3, True
        s.get(AccountModel, review).last_status = 'unverified'
        s.get(AccountModel, manual).last_status = 'manual_required'
        s.get(AccountModel, unknown).site_id = None
        site = s.exec(select(SiteModel).where(SiteModel.key == 'agentrouter')).one()
        site.enabled = False
        s.add(AccountModel(name='not a session', site_key='agentrouter', secret_cipher=b'x',
                           auth_type='password', session_expires_at=NOW))
        s.commit()
    report = web.accounts.list_issues()
    assert report['counts'] == {'hold': 1, 'review': 2, 'failed': 1, 'expired': 1,
                                'expiring': 1, 'total': 4, 'unknown': 2}
    assert report['accounts'][0]['id'] == held
    assert report['accounts'][-1]['id'] == soon
    assert web.accounts.issue_summary()['accounts'] == report['accounts']
    for kind, ids in [('hold', {held}), ('review', {manual, review}), ('unknown', {unknown, review}),
                      ('expired', {held}), ('expiring', {soon}), ('failed', {held})]:
        page = web.accounts.list_issues(kind=kind)
        assert {row['id'] for row in page['accounts']} == ids
        assert page['counts'] == report['counts']
    scoped = web.accounts.list_issues(kind='expired', site_key='agentrouter')
    assert scoped['counts']['total'] == scoped['counts']['expiring'] == 1 and scoped['total'] == 0
    assert not scoped['accounts']
    assert web.accounts.list_issues(site_key='anyrouter')['total'] == 3
    assert '站点已停用' not in web.client.get('/issues?kind=unknown').text
    assert '定时已暂停' in web.client.get('/issues?kind=expiring').text
    web.provider.assert_not_awaited()


def test_overview_warns_even_without_runs_and_replacement_only_resolves_expiry(web):
    identifier = add_session(web, 604801)
    dashboard = lambda: web.client.get('/', headers={'HX-Request': 'true'}).text
    assert 'href="/issues?kind=expiring"' not in dashboard()
    web.accounts.clock = lambda: NOW + timedelta(seconds=1)
    assert '7 天内到期 1' in dashboard()
    web.accounts.clock = lambda: NOW + timedelta(seconds=604801)
    assert 'Session 已到期 1' in dashboard()
    with web.factory() as s:
        s.get(AccountModel, identifier).manual_hold = True
        s.commit()
    response = post(web, f'/accounts/{identifier}/credentials', {'auth_type': 'session', 'cookie_input': 'session=' + PRIVATE})
    assert response.status_code == 200 and PRIVATE not in response.text and 'Session 已到期' not in response.text
    assert web.accounts.list_issues(kind='hold')['total'] == 1
    assert web.accounts.list_issues(kind='expired')['total'] == 0
    assert '有效期未知' in web.client.get(f'/accounts/{identifier}/edit').text
    assert '定位到账号' in web.client.get('/issues').text
    assert 'Session 已到期' not in dashboard()
    web.checkin_spy.submit_batch.assert_not_called()
    web.provider.assert_not_awaited()


def test_private_projection_stable_pages_constant_selects_no_decryption(web, monkeypatch):
    web.accounts.clock = lambda: NOW
    with web.factory() as s:
        for i in range(PAGE_SIZE * 2 + 1):
            s.add(AccountModel(site_key='anyrouter', name=f'opaque{i}', secret_cipher=b'not decryptable',
                               note=PRIVATE, api_user=PRIVATE, session_expires_at=NOW))
        s.commit()
        engine = s.get_bind()
    spy = Mock(side_effect=AssertionError('unexpected decrypt'))
    monkeypatch.setattr(web.box, 'decrypt', spy)
    calls = []
    def capture(conn, cursor, sql, params, context, many):
        if sql.lstrip().upper().startswith('SELECT'):
            calls.append(sql.lower())
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        page = web.accounts.list_issues(page=2)
        assert len(calls) == 3
        summary = web.accounts.issue_summary()
        assert len(calls) == 5
        assert len(summary['accounts']) == 8 and summary['total'] == PAGE_SIZE * 2 + 1
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert [row['id'] for row in page['accounts']] == list(range(PAGE_SIZE + 1, PAGE_SIZE * 2 + 1))
    assert page['pages'] == 3
    assert all(column not in ' '.join(calls) for column in ('secret_cipher', 'api_user', 'note', 'proxy', 'run_logs', 'traces'))
    assert 'limit' in calls[2] and 'limit' in calls[4]
    path = '/issues?kind=expired&site_key=anyrouter&page='
    html = web.client.get(path + '2').text
    elements = Elements(html)
    assert elements.select('a', rel='prev', href=path + '1') and elements.select('a', rel='next', href=path + '3')
    assert len(Elements(web.client.get(path + '999').text).select('li', **{'data-issue-account': '41'})) == 1
    assert PRIVATE not in html
    spy.assert_not_called()


def test_escaped_read_only_issue_center_deadlines_and_service_failure(web, caplog):
    identifier = add_session(web, 60, name='<img src=x>', group_name='<alert>')
    with web.factory() as s:
        s.exec(select(SiteModel).where(SiteModel.key == 'anyrouter')).one().timezone = 'America/New_York'
        s.commit()
    response = web.client.get('/issues?kind=expiring')
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    html = response.text
    assert '&lt;img src=x&gt;' in html and '&lt;alert&gt;' in html and '<img src=x>' not in html
    assert '2026-12-11 23:01:00 (America/New_York, UTC-05:00)' in html
    assert f'/accounts/{identifier}/history' in html and f'/accounts/{identifier}/edit' in html
    assert all(token not in html for token in (PRIVATE, 'hidden-api-user', 'sensitive-note', 'secret_cipher', 'hx-post=', '/trigger'))
    assert 'Session 7 天内到期' in web.client.get('/accounts').text
    assert 'data-filter-group="attention"' in web.client.get('/accounts').text
    assert '2026-12-11 23:01:00' in web.client.get(f'/accounts/{identifier}/edit').text
    web.account_spy.list_issues.side_effect = RuntimeError(PRIVATE)
    failed = web.client.get('/issues')
    assert failed.status_code == 503 and PRIVATE not in failed.text + caplog.text
    web.checkin_spy.submit_batch.assert_not_called()
    web.provider.assert_not_awaited()


@pytest.mark.parametrize('query,code', [('kind=all', 422), ('kind=total', 422), ('page=0', 422),
                                         ('page=1000001', 422), ('site_key=missing', 404), ('site_key=%3C', 422)])
def test_filter_validation_and_proxy_boundary(web, query, code):
    assert web.client.get('/issues?' + query, headers={'X-Admin-Token': 'wrong'}).status_code == 401
    web.account_spy.list_issues.assert_not_called()
    assert web.client.get('/issues?' + query).status_code == code
    assert web.client.post('/issues', headers={'X-CSRF-Token': web.client.cookies['checkin_csrf']}).status_code == 405
    web.provider.assert_not_awaited()


@pytest.mark.parametrize('proxy', [{}, {'clear_proxy': 'true'}, {'proxy_override': 'https://host.example:8443'}])
def test_old_credential_drawer_cannot_overwrite_newer_credentials_or_deadline(web, proxy):
    identifier = add_session(web, 60)
    path = f'/accounts/{identifier}/credentials'
    def editor_token():
        editor = Elements(web.client.get(f'/accounts/{identifier}/edit', headers={'HX-Request': 'true'}).text)
        form = next(item for item in editor.forms if item['attrs']['action'] == path)
        return next(field['value'] for field in form['inputs'] if field.get('name') == 'expected_selection')
    token = editor_token()
    payload = {'auth_type': 'session', 'cookie_input': 'Set-Cookie: session=offline-value; Max-Age=3600',
               'expected_selection': token, **proxy}
    saved = post(web, path, payload)
    assert saved.status_code == 200 and 'Session 7 天内到期' in saved.text
    assert 'offline-value' not in saved.text and editor_token() != token
    with web.factory() as s:
        before = s.get(AccountModel, identifier).secret_cipher
    for stale in (token, ''):
        rejected = post(web, path, {**payload, 'expected_selection': stale, 'cookie_input': 'session=' + PRIVATE})
        assert rejected.status_code == 422 and PRIVATE not in rejected.text
    with web.factory() as s:
        assert s.get(AccountModel, identifier).secret_cipher == before
    assert web.accounts.get_account(identifier)['session_expires_at'] == NOW + timedelta(hours=1)
    web.provider.assert_not_awaited()


def test_unrepresentable_local_deadline_does_not_break_a_page():
    assert display_time(datetime.max, 'Asia/Shanghai').startswith('时间未知')
