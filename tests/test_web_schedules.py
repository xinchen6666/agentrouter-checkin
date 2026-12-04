"""Daily schedule UI accepts wall-clock inputs without changing runner behavior."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import Session, select

from checkin_app.bot.commands import BotAdminGate
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.web.app import AccountEditInput, AccountInput, create_app
from checkin_app.web.runtime import WebServices
from checkin_app.web.schedules import schedule_view
from checkin_app.web.settings import WebSettings

TOKEN = 'schedule-test-admin-token'
SECRET = 'schedule-fixture-token-not-returned'
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


def daily(**overrides):
    return {'name': 'daily', 'schedule_mode': 'daily', 'daily_time': '01:00',
            'jitter_minutes': '30', 'jitter_extra_seconds': '0', **overrides}


@pytest.mark.parametrize('time,expression', [('00:00', '0 0 * * *'), ('01:05', '5 1 * * *'),
                                           ('12:30', '30 12 * * *'), ('23:59', '59 23 * * *')])
@pytest.mark.parametrize('minutes,seconds,total', [(0, 0, 0), (30, 0, 1800), (30, 17, 1817),
                                                 (0, 59, 59), (1440, 0, 86400)])
def test_daily_form_canonicalizes_server_side_and_preserves_seconds(time, expression, minutes, seconds, total):
    model = AccountEditInput.model_validate(daily(daily_time=time, jitter_minutes=str(minutes),
                                                 jitter_extra_seconds=str(seconds), cron_expr='not trusted',
                                                 jitter_seconds='not trusted'))
    assert model.cron_expr == expression and model.jitter_seconds == total
    values = model.model_dump()
    assert not {'schedule_mode', 'daily_time', 'jitter_minutes', 'jitter_extra_seconds'} & values.keys()


@pytest.mark.parametrize('time', ['', '1:00', '01:0', '24:00', '23:60', '12:00:00', '12:00Z',
                                 ' 01:00', '01:00 ', '01:00\n', '０１:００', None, 100])
def test_invalid_daily_time_is_rejected(time):
    with pytest.raises(ValidationError):
        AccountEditInput.model_validate(daily(daily_time=time))


@pytest.mark.parametrize('minutes,seconds', [('-1', '0'), ('1441', '0'), ('1440', '1'),
                                            ('0', '60'), ('0', '-1'), ('1.5', '0'), ('+1', '0'),
                                            ('', '0'), (True, 0), (0, False), (0.0, 0),
                                            ('0', '0.0'), ('999999999999', '0')])
def test_invalid_daily_delay_is_rejected(minutes, seconds):
    with pytest.raises(ValidationError):
        AccountEditInput.model_validate(daily(jitter_minutes=minutes, jitter_extra_seconds=seconds))


def test_daily_extra_seconds_defaults_to_zero_and_minutes_are_required():
    values = daily()
    values.pop('jitter_extra_seconds')
    assert AccountEditInput.model_validate(values).jitter_seconds == 1800
    values.pop('jitter_minutes')
    with pytest.raises(ValidationError):
        AccountEditInput.model_validate(values)


@pytest.mark.parametrize('mode', [None, 'custom'])
def test_custom_and_legacy_ignore_unused_daily_controls_without_changing_cron(mode):
    expression = '  */17  3-8 * * 1,3,5  '
    values = daily(schedule_mode=mode, daily_time='invalid', jitter_minutes='', jitter_extra_seconds='garbage',
                   cron_expr=expression, jitter_seconds='1817')
    model = AccountEditInput.model_validate(values)
    assert model.cron_expr == expression and model.jitter_seconds == 1817
    assert model.daily_time == '' and model.jitter_minutes is None


def test_legacy_create_defaults_and_edit_required_fields_remain_compatible():
    created = AccountInput.model_validate({'name': 'legacy', 'site_key': 'agentrouter'})
    assert created.cron_expr == '0 1 * * *' and created.jitter_seconds == 1800
    for missing in ['cron_expr', 'jitter_seconds']:
        values = {'name': 'edit', 'cron_expr': '0 1 * * *', 'jitter_seconds': 1800}
        values.pop(missing)
        with pytest.raises(ValidationError):
            AccountEditInput.model_validate(values)
    for mode in ['weekly', '', 'DAILY']:
        with pytest.raises(ValidationError):
            AccountEditInput.model_validate(daily(schedule_mode=mode))


@pytest.mark.parametrize('expression,mode,time', [
    ('0 1 * * *', 'daily', '01:00'), ('05 01 * * *', 'daily', '01:05'),
    (' 5\t23 * * * ', 'daily', '23:05'), ('59 23 * * *', 'daily', '23:59'),
    ('*/5 1 * * *', 'custom', '01:00'), ('0 1 * * MON', 'custom', '01:00'),
    ('0 1 1 * *', 'custom', '01:00'), ('0 1 * 12 *', 'custom', '01:00'),
    ('0 1-3 * * *', 'custom', '01:00'), ('0 1 * * * *', 'custom', '01:00'),
    ('60 1 * * *', 'custom', '01:00'), ('0 24 * * *', 'custom', '01:00'),
])
def test_schedule_view_only_labels_simple_daily_cron(expression, mode, time):
    shown = schedule_view({'cron_expr': expression, 'jitter_seconds': 1817})
    assert shown['mode'] == mode and shown['daily_time'] == time
    assert shown['cron_expr'] == expression
    assert shown['jitter_minutes'] == 30 and shown['jitter_extra_seconds'] == 17
    assert shown['label'] == ('每天 ' + time if mode == 'daily' else '自定义计划')
    assert shown['window_label'] is None if mode == 'custom' else shown['window_label']


@pytest.mark.parametrize('seconds,label,window', [
    (0, '无随机延迟', '每天 23:50'),
    (1800, '随机延迟 0–30 分钟', '每天 23:50–次日 00:20（随机窗口参考）'),
    (1817, '随机延迟 0–30 分钟 17 秒', '每天 23:50–次日 00:20:17（随机窗口参考）'),
    (15, '随机延迟 0–15 秒', '每天 23:50–23:50:15（随机窗口参考）'),
    (86400, '随机延迟 0–1440 分钟', '每天 23:50–次日 23:50（随机窗口参考）'),
])
def test_schedule_view_describes_exact_delay_and_next_day_reference(seconds, label, window):
    shown = schedule_view({'cron_expr': '50 23 * * *', 'jitter_seconds': seconds})
    assert shown['delay_label'] == label and shown['window_label'] == window
    assert shown['jitter_seconds'] == seconds


def test_default_schedule_view_matches_legacy_create_defaults():
    shown = schedule_view(None)
    assert shown['mode'] == 'daily' and shown['daily_time'] == '01:00'
    assert shown['cron_expr'] == '0 1 * * *' and shown['jitter_seconds'] == 1800
    assert shown['window_label'] == '每天 01:00–01:30（随机窗口参考）'


@pytest.fixture
def web(tmp_path):
    engine = init_db(create_db_engine(tmp_path / 'schedule.db'))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / 'schedule.key')
    rng = SimpleNamespace(randint=lambda lower, upper: 0)
    accounts = AccountService(factory, box, clock=lambda: NOW, rng=rng)
    account_spy = Mock(wraps=accounts)
    provider = AsyncMock(side_effect=AssertionError('Schedule save must never execute check-in'))
    runner = CheckinRunner(factory, box, run_checkin_fn=provider, clock=lambda: NOW, site_interval=(0, 0))
    checkins = CheckinService(factory, runner, clock=lambda: NOW)
    settings = WebSettings(_env_file=None, admin_token=TOKEN)
    services = WebServices(account_spy, checkins, SiteService(factory, box), BotAdminGate(factory))
    with TestClient(create_app(settings, services=services)) as client:
        client.headers['X-Admin-Token'] = TOKEN
        assert client.get('/accounts').status_code == 200
        yield SimpleNamespace(client=client, accounts=accounts, account_spy=account_spy,
                              provider=provider, factory=factory)
    engine.dispose()


def post(web, path, values, *, csrf=True, **headers):
    if csrf:
        headers['X-CSRF-Token'] = web.client.cookies['checkin_csrf']
    return web.client.post(path, data=values, headers={'HX-Request': 'true', **headers})


def create_values(**changes):
    return daily(site_key='agentrouter', auth_type='access_token', access_token=SECRET, **changes)


def create_account(web):
    return web.accounts.create_account(name='existing', site_key='agentrouter',
                                      credentials={'auth_type': 'access_token', 'access_token': SECRET})


def assert_no_execution(web):
    web.provider.assert_not_called()
    with web.factory() as session:
        assert session.exec(select(RunLogModel)).all() == []
        assert session.exec(select(NotificationOutboxModel)).all() == []


def test_daily_create_and_edit_use_only_original_service_fields(web):
    response = post(web, '/accounts', create_values(daily_time='06:07', jitter_minutes='30', jitter_extra_seconds='17',
                                                    cron_expr='invalid hidden value', jitter_seconds=''))
    assert response.status_code == 200 and SECRET not in response.text
    account = web.accounts.list_accounts()[0]
    assert account['cron_expr'] == '7 6 * * *' and account['jitter_seconds'] == 1817
    payload = web.account_spy.create_account.call_args.args[0]
    assert set(payload) == {'name', 'site_key', 'cron_expr', 'jitter_seconds', 'note', 'proxy_override'}
    response = post(web, f"/accounts/{account['id']}", daily(daily_time='23:59', jitter_minutes='0',
                                                          jitter_extra_seconds='29', note='kept'))
    assert response.status_code == 200
    web.account_spy.update_account.assert_called_once_with(account['id'], {
        'name': 'daily', 'cron_expr': '59 23 * * *', 'jitter_seconds': 29, 'note': 'kept'})
    assert_no_execution(web)


@pytest.mark.parametrize('fields', [
    {'daily_time': '25:00'}, {'daily_time': '1:00'}, {'jitter_minutes': '1440', 'jitter_extra_seconds': '1'},
    {'schedule_mode': 'custom', 'cron_expr': 'not cron', 'jitter_seconds': '0'},
    {'schedule_mode': 'custom', 'cron_expr': '0 1 * * *', 'jitter_seconds': '-1'},
    {'schedule_mode': 'custom', 'cron_expr': '0 1 * * *', 'jitter_seconds': '86401'},
])
def test_route_rejects_invalid_active_mode_with_stable_private_error(web, fields):
    response = post(web, '/accounts', create_values(**fields))
    assert response.status_code == 422
    assert SECRET not in response.text and TOKEN not in response.text
    assert web.accounts.list_accounts() == []
    assert_no_execution(web)


def test_complex_custom_expression_and_seconds_survive_save(web):
    account = create_account(web)
    expression = '*/17 3-8 * * 1,3,5'
    values = daily(schedule_mode='custom', daily_time='', jitter_minutes='', jitter_extra_seconds='',
                   cron_expr=expression, jitter_seconds='1817')
    response = post(web, f"/accounts/{account['id']}", values)
    assert response.status_code == 200
    saved = web.accounts.get_account(account['id'])
    assert saved['cron_expr'] == expression and saved['jitter_seconds'] == 1817
    assert schedule_view(saved)['mode'] == 'custom'
    assert_no_execution(web)


def test_legacy_post_contract_remains_usable(web):
    values = {'name': 'legacy', 'site_key': 'agentrouter', 'auth_type': 'access_token', 'access_token': SECRET}
    assert post(web, '/accounts', values).status_code == 200
    account = web.accounts.list_accounts()[0]
    assert account['cron_expr'] == '0 1 * * *' and account['jitter_seconds'] == 1800
    assert post(web, f"/accounts/{account['id']}", {'name': 'legacy-edit', 'cron_expr': '5 2 * * *', 'jitter_seconds': '45'}).status_code == 200
    assert post(web, f"/accounts/{account['id']}", {'name': 'missing-old-fields'}).status_code == 422
    assert_no_execution(web)


@pytest.mark.parametrize('path', ['/accounts', '/accounts/1'])
def test_schedule_mutations_still_require_csrf(web, path):
    create_account(web)
    values = create_values() if path == '/accounts' else daily()
    assert post(web, path, values, csrf=False).status_code == 403
    assert post(web, path, values, Origin='https://other.invalid').status_code == 403
    web.account_spy.create_account.assert_not_called()
    web.account_spy.update_account.assert_not_called()
    assert_no_execution(web)


@pytest.mark.parametrize('zone,expected', [('Asia/Shanghai', datetime(2026, 12, 2, 17, 15, tzinfo=UTC)),
                                         ('Asia/Tokyo', datetime(2026, 12, 2, 16, 15, tzinfo=UTC)),
                                         ('UTC', datetime(2026, 12, 3, 1, 15, tzinfo=UTC))])
def test_daily_schedule_keeps_site_wall_clock_semantics(web, zone, expected):
    with web.factory() as session:
        site = session.exec(select(SiteModel).where(SiteModel.key == 'agentrouter')).one()
        site.timezone = zone
        session.add(site)
        session.commit()
    assert post(web, '/accounts', create_values(daily_time='01:15', jitter_minutes='0')).status_code == 200
    account = web.accounts.list_accounts()[0]
    assert account['timezone'] == zone and account['next_run_at'] == expected
    assert account['cron_expr'] == '15 1 * * *'
    assert schedule_view(account)['label'] == '每天 01:15'
    assert_no_execution(web)


def schedule_controls(html):
    from html.parser import HTMLParser

    class Controls(HTMLParser):
        def __init__(self):
            super().__init__()
            self.active = False
            self.fields = {}
            self.mode = None
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'fieldset' and 'data-schedule-fields' in attrs:
                self.active = True
            if self.active and tag == 'input':
                self.fields[attrs.get('name')] = attrs
            if self.active and tag == 'option' and 'selected' in attrs:
                self.mode = attrs['value']
        def handle_endtag(self, tag):
            if tag == 'fieldset':
                self.active = False

    result = Controls()
    result.feed(html)
    return result


def test_daily_editor_contains_native_clock_and_minute_inputs_without_active_cron(web):
    account = create_account(web)
    page = web.client.get(f"/accounts/{account['id']}/edit", headers={'HX-Request': 'true'})
    controls = schedule_controls(page.text)
    assert controls.mode == 'daily'
    assert controls.fields['daily_time']['type'] == 'time'
    assert controls.fields['daily_time']['value'] == '01:00'
    assert controls.fields['jitter_minutes']['value'] == '30'
    assert 'disabled' not in controls.fields['daily_time']
    assert 'disabled' in controls.fields['cron_expr']
    assert 'disabled' in controls.fields['jitter_seconds']
    listing = web.client.get('/accounts', headers={'HX-Request': 'true'}).text
    assert '每天 01:00' in listing and '随机延迟 0–30 分钟' in listing
    assert '<code>0 1 * * *</code>' not in listing
    assert '下次预计' in listing and '修改时间' in listing
    assert_no_execution(web)


def test_custom_editor_preserves_advanced_rule_and_remainder_fields(web):
    account = create_account(web)
    web.accounts.update_account(account['id'], cron_expr='*/17 3-8 * * 1,3,5', jitter_seconds=1817)
    page = web.client.get(f"/accounts/{account['id']}/edit", headers={'HX-Request': 'true'})
    controls = schedule_controls(page.text)
    assert controls.mode == 'custom'
    assert controls.fields['cron_expr']['value'] == '*/17 3-8 * * 1,3,5'
    assert controls.fields['jitter_seconds']['value'] == '1817'
    assert controls.fields['jitter_extra_seconds']['value'] == '17'
    assert 'disabled' in controls.fields['daily_time']
    assert 'disabled' not in controls.fields['cron_expr']
    assert_no_execution(web)


def test_new_account_schedule_is_independent_of_open_editor(web):
    account = create_account(web)
    web.accounts.update_account(account['id'], cron_expr='45 6 * * *', jitter_seconds=1817)
    page = web.client.get(f"/accounts/{account['id']}/edit")
    # The last schedule fieldset belongs to add-account, not the opened editor.
    controls = schedule_controls(page.text)
    assert controls.fields['daily_time']['value'] == '01:00'
    assert controls.fields['jitter_minutes']['value'] == '30'
    assert controls.fields['jitter_extra_seconds']['value'] == '0'
    assert 'data-timezone="Asia/Shanghai"' in page.text
    for asset in ['schedules.js', 'schedules.css']:
        response = web.client.get('/static/' + asset)
        assert response.status_code == 200 and response.content
    assert_no_execution(web)
