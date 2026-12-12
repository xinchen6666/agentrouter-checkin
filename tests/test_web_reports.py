"""Read-only report UI and spreadsheet-safe daily exports, using offline SQLite."""
import csv
from datetime import UTC, datetime
from io import StringIO
from unittest.mock import Mock

import pytest
from sqlmodel import select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.report_csv import encode_report
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from test_web_frontend import Elements
from test_web_routes import PRIVATE, TOKEN, web  # noqa: F401

NOW = datetime(2024, 2, 29, 6, tzinfo=UTC)
MONTH = '/reports?month=2024-02&site_key=agentrouter'
CSV = '/reports/export.csv?start=2024-02-01&end=2024-02-29'


def _data(web, *, previous=4, current=6):
    web.checkins.clock = lambda: NOW
    with web.factory() as s:
        for site, name in (('agentrouter', '<script>"查,看"</script>'), ('anyrouter', '外站账号')):
            a = AccountModel(name=name, site_key=site, note=PRIVATE, api_user=PRIVATE, proxy_override=PRIVATE,
                             secret_cipher=PRIVATE.encode(), group_name='日常')
            s.add(a)
            s.flush()
            values = ([('01-31', 'success', previous), ('02-01', 'success', current),
                       ('02-01', 'failed', None), ('02-02', 'already', 0), ('02-29', 'already', None)]
                      if site == 'agentrouter' else [('02-05', 'success', 9)])
            for label, status, reward in values:
                s.add(RunLogModel(account_id=a.id, site_key=site, business_date='2024-' + label,
                                  started_at=NOW, status=status, reward=reward or 0, message=PRIVATE,
                                  domain_used=PRIVATE, balance_after={'quota': PRIVATE}, traces=[{'test': PRIVATE}],
                                  evidence={'reward_confirmed': reward, 'sensitive': PRIVATE}))
        s.commit()


def _csv(response):
    assert response.status_code == 200
    assert response.headers['content-type'] == 'text/csv; charset=utf-8'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.content.startswith(b'\xef\xbb\xbf')
    assert PRIVATE not in response.text and TOKEN not in response.text
    return list(csv.reader(StringIO(response.content.decode('utf-8-sig'), newline='')))


def test_leap_month_rates_confirmation_and_csv_use_the_same_account_days(web, monkeypatch):
    _data(web)
    spy = Mock(side_effect=AssertionError('must not decrypt'))
    monkeypatch.setattr(web.box, 'decrypt', spy)
    response = web.client.get(MONTH)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    html = response.text
    assert all(s in html for s in ('2024-02 已确认奖励', '$6.00', '$4.00', '+50.0%', '66.7%', '75.0%',
                                   '已确认 2 · 未确认 1 个账号日', '尝试 4 次', '2 / 3 个账号日'))
    assert all(s not in html for s in ('外站账号', PRIVATE, TOKEN, '<script>"查,看"', 'hx-post=', 'hx-trigger='))
    assert '&lt;script&gt;' in html
    doc = Elements(html)
    assert doc.select('a', href='/reports', **{'aria-current': 'page'})
    assert len(doc.select('input', name='calendar-day')) == 29
    assert doc.select('input', name='calendar-day', value='2024-02-29', checked=None)
    assert doc.select('a', href='/reports?month=2024-01&site_key=agentrouter&dimension=account&order=reward')
    assert doc.select('a', href='/reports?month=2024-03&site_key=agentrouter&dimension=account&order=reward')
    assert doc.select('form', method='get', action='/reports/export.csv')
    assert doc.select('input', name='start', value='2024-02-01') and doc.select('input', name='end', value='2024-02-29')
    assert len(doc.select('option', value='agentrouter', selected=None)) == 2
    response = web.client.get(CSV + '&site_key=agentrouter')
    assert response.headers['content-disposition'] == 'attachment; filename="checkin-2024-02-01_2024-02-29.csv"'
    header, first, zero, unknown = _csv(response)
    assert len(header) == 10 and header[0] == '业务日期'
    assert first == ['2024-02-01', 'agentrouter', 'AgentRouter', '1', '<script>"查,看"</script>', '日常', '失败', '2', '已确认', '6']
    assert zero[-4:] == ['已签', '1', '已确认', '0']
    assert unknown[-4:] == ['已签', '1', '未确认', '']
    assert len(_csv(web.client.get(CSV))) == 5
    spy.assert_not_called()
    web.provider.assert_not_awaited()
    web.checkin_spy.submit_batch.assert_not_called()
    web.checkin_spy.trigger_checkin.assert_not_awaited()


@pytest.mark.parametrize('prev,cur,delta', [(1, 0, '-100.0%'), (3, 2, '-33.3%'), (0, 5, '环比 —'), (None, 5, '环比 —')])
def test_change_never_divides_by_zero_or_treats_unknown_as_cash(web, prev, cur, delta):
    _data(web, previous=prev, current=cur)
    html = web.client.get(MONTH).text
    assert delta in html and 'inf%' not in html and 'nan%' not in html


def test_empty_month_unknown_only_and_explicit_zero_are_different(web):
    web.checkins.clock = lambda: NOW
    html = web.client.get('/reports').text
    assert '所选月份和站点暂无签到记录' in html and '$0.00' not in html and '0.0%' not in html
    assert len(_csv(web.client.get(CSV))) == 1
    _data(web, previous=None)
    january = web.client.get('/reports?month=2024-01').text
    assert '未确认' in january and '环比 —' in january and '$0.00' not in january
    assert '100.0%' in january
    february = web.client.get(MONTH).text
    assert '$0.00' in february and '环比 —' in february


@pytest.mark.parametrize('prefix', ['=', '+', '-', '@', '\t=', '　＝', '\ufeff +', '\u200b＠', '\r\n-', '  +'])
def test_csv_protects_untrusted_formula_prefixes_and_quotes_fields(prefix):
    value = prefix + '1, "中文"'
    raw = encode_report([dict(day='2024-02-01', site_key='a', site_name=value, name=value,
                              group_name=value, account_id=3, status=PRIVATE, attempts=2, reward=0.000125, known=1,
                              traces=[PRIVATE])]).decode('utf-8-sig')
    header, data = list(csv.reader(StringIO(raw, newline='')))
    assert len(data) == len(header) == 10
    assert raw.count('\r\n') == 2 and PRIVATE not in raw
    for index in (2, 4, 5):
        assert data[index].startswith("'") and data[index].endswith('1, "中文"')
    assert data[-1] == '0.000125' and data[6] == '未知'


def test_real_csv_protects_site_account_and_group_names(web):
    _data(web)
    with web.factory() as s:
        s.get(AccountModel, 1).name = '\t=1+2'
        s.get(AccountModel, 1).group_name = '+123'
        s.exec(select(SiteModel).where(SiteModel.key == 'agentrouter')).one().name = '@名称'
        s.commit()
    row = _csv(web.client.get(CSV))[1]
    assert row[2:6] == ["'@名称", '1', "' =1+2", "'+123"]


def test_pager_carries_scope_and_ranking_options(web):
    with web.factory() as s:
        for index in range(21):
            a = AccountModel(name=f'account{index:02}', site_key='agentrouter', secret_cipher=b'x', group_name=f'组{index:02}')
            s.add(a)
            s.flush()
            s.add(RunLogModel(account_id=a.id, site_key='agentrouter', business_date='2024-02-01', status='already'))
        s.commit()
    path = MONTH + '&dimension=group&order=reliability&page='
    first, last = web.client.get(path + '1').text, web.client.get(path + '99999').text
    assert Elements(first).select('a', rel='next', href=path + '2')
    assert Elements(last).select('a', rel='prev', href=path + '1')
    assert '组20' not in first and '组20' in last and '组19' not in last
    assert '分组排行' in last and Elements(last).select('ol', start='21')
    assert '站点排行' in web.client.get(MONTH + '&dimension=site').text


@pytest.mark.parametrize('path,code', [
    ('/reports?month=2024-13', 422), ('/reports?month=2024-2', 422), ('/reports?site_key=unknown', 404),
    ('/reports?page=0', 422), ('/reports?dimension=all', 422), ('/reports?order=' + PRIVATE, 422),
    ('/reports/export.csv', 422), (CSV + '&site_key=unknown', 404), (CSV + '&site_key=%23', 422),
    (CSV + '&site=anyrouter', 422), (CSV + '&site_key=anyrouter&site_key=', 422),
    ('/reports/export.csv?start=2024-01-01&end=2025-01-01', 422),
    ('/reports/export.csv?start=2024-01-11&end=2024-01-10', 422),
    ('/reports/export.csv?start=2024-01-11&end=2024-02-%0A', 422),
])
def test_auth_before_input_and_bad_filters_never_download(web, path, code):
    assert web.client.get(path, headers={'X-Admin-Token': 'wrong'}).status_code == 401
    assert not web.checkin_spy.mock_calls
    response = web.client.get(path)
    assert response.status_code == code and 'content-disposition' not in response.headers
    assert PRIVATE not in response.text and TOKEN not in response.text
    assert web.client.post(path).status_code == 405
    web.provider.assert_not_awaited()


def test_service_errors_are_safe_and_not_partial_downloads(web, caplog):
    web.checkin_spy.export_report_csv.side_effect = SafeUserError('report_export_limit')
    rejected = web.client.get(CSV)
    assert rejected.status_code == 422 and '10,000' in rejected.text and 'content-disposition' not in rejected.headers
    for method, path in [('get_monthly_report', MONTH), ('export_report_csv', CSV)]:
        getattr(web.checkin_spy, method).side_effect = RuntimeError(PRIVATE)
        response = web.client.get(path)
        assert response.status_code == 503 and PRIVATE not in response.text + caplog.text
        assert 'content-disposition' not in response.headers
