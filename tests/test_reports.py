"""Account-day reporting over offline SQLite/WAL fixtures only."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.reports import export_rows, monthly_report
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.infra.query_functions import reward_is_known

NOW = datetime(2024, 2, 29, 16, 30, tzinfo=UTC)
ZERO = dict(days=0, success=0, failed=0, unverified=0, manual_required=0, attempts=0, reward=0, known=0, unknown=0)
PRIVATE = 'fixture-only-secret'


@pytest.fixture
def db(tmp_path):
    engine = init_db(create_db_engine(tmp_path / 'reports.db'))
    try:
        with Session(engine, expire_on_commit=False) as session:
            session.exec(select(SiteModel).where(SiteModel.key == 'anyrouter')).one().timezone = 'America/New_York'
            session.commit()
            yield session
    finally:
        engine.dispose()


def account(db, name='A', group='', site='agentrouter', **kw):
    a = AccountModel(site_key=site, name=name, group_name=group, note=PRIVATE, api_user=PRIVATE,
                     secret_cipher=PRIVATE.encode(), proxy_override=PRIVATE, **kw)
    db.add(a)
    db.flush()
    return a.id


def run(db, identifier, day, status='success', *, site='agentrouter', reward=0, evidence=None, start=NOW, **kw):
    row = RunLogModel(account_id=identifier, site_key=site, business_date=day, status=status, started_at=start,
                      reward=reward, evidence=evidence or {}, message=PRIVATE, domain_used=PRIVATE,
                      traces=[{'private': PRIVATE}], **kw)
    db.add(row)
    db.flush()
    return row.id


def test_default_zone_month_leap_year_empty_metrics_navigation_and_bounds(db):
    report = monthly_report(db, NOW)
    assert (report['month'], report['previous_month'], report['next_month']) == ('2024-03', '2024-02', '2024-04')
    assert report['current'] == report['previous'] == ZERO
    assert report['lifetime'] == {'days': 0, 'success': 0}
    assert not report['rankings'] and report['page'] == report['pages'] == 1 and report['total'] == 0
    assert len(report['days']) == 31 and report['days'][0] == dict(ZERO, day='2024-03-01')
    assert report['sites'] == [{'key': 'agentrouter', 'name': 'AgentRouter'}, {'key': 'anyrouter', 'name': 'AnyRouter'}]
    selected = monthly_report(db, NOW, site_key='anyrouter')
    assert selected['month'] == '2024-02' and selected['start'] == '2024-02-01' and selected['end'] == '2024-02-29'
    assert len(selected['days']) == 29 and selected['days'][-1] == dict(ZERO, day='2024-02-29')
    assert monthly_report(db, NOW, month='1970-01')['previous_month'] == ''
    assert monthly_report(db, NOW, month='9998-12')['next_month'] == ''
    assert monthly_report(db, NOW, month='2000-12')['next_month'] == '2001-01'
    assert monthly_report(db, NOW, month='2000-01')['previous_month'] == '1999-12'
    assert export_rows(db, NOW, start='2024-01-01', end='2024-12-31') == []


@pytest.mark.parametrize('options', [
    {'month': bad} for bad in ('2024-1', '2024-13', '2024-00', ' 2024-03', '2024-03\n', '２０２４-０３',
                              '1969-12', '9999-01', '2000-02-01', None, False)
] + [{'dimension': 'name'}, {'dimension': []}, {'order': 'random'}, {'order': {}}, {'page': True},
     {'page': '1'}, {'page': 0}, {'page': 1000001}, {'site_key': None}])
def test_invalid_monthly_options(db, options):
    with pytest.raises(SafeUserError) as error:
        monthly_report(db, NOW, **options)
    assert error.value.code == 'invalid_report'


@pytest.mark.parametrize('start,end', [
    ('2023-02-29', '2023-03-01'), ('2024-01-01', '2025-01-01'), ('2024-02-01', '2024-01-31'),
    ('20240101', '2024-01-01'), ('2024-01-01', '2024-01-01T00:00:00'), ('2024-01-01', '2024-W01-1'),
    ('', '2024-01-01'), ('2024-01-01', None), ('0000-01-01', '0000-01-01'),
])
def test_invalid_export_ranges(db, start, end):
    with pytest.raises(SafeUserError) as error:
        export_rows(db, NOW, start=start, end=end)
    assert error.value.code == 'invalid_report'


def test_unknown_site_is_not_silently_all_sites(db):
    for key in ("' OR 1=1 --", ' ', 'AGENTROUTER', 'x'*65, '_agentrouter', 'anyrouter\n', None):
        with pytest.raises(SafeUserError) as error:
            monthly_report(db, NOW, site_key=key)
        assert error.value.code == 'invalid_report'
        with pytest.raises(SafeUserError) as error:
            export_rows(db, NOW, start='2024-02-29', end='2024-02-29', site_key=key)
        assert error.value.code == 'invalid_report'
    for key in ('missing', 'another_site-1'):
        with pytest.raises(LookupError):
            monthly_report(db, NOW, site_key=key)
        with pytest.raises(LookupError):
            export_rows(db, NOW, start='2024-02-29', end='2024-02-29', site_key=key)


def test_incremental_credit_independent_of_final_status_and_attempts(db):
    a = account(db, group='G', enabled=False)
    run(db, a, '2020-01-03', 'failed')
    run(db, a, '2024-02-29', reward=3)
    run(db, a, '2024-03-01', 'already')
    run(db, a, '2024-03-01', reward=2, evidence={'reward_confirmed': 2})
    run(db, a, '2024-03-01', 'already', reward=5, evidence={'reward_confirmed': 7})
    run(db, a, '2024-03-01', 'failed', reward=99, evidence={'reward_confirmed': 99})
    run(db, a, '2024-03-02', 'already', evidence={'reward_confirmed': 0})
    run(db, a, '2024-03-03', 'unverified')
    run(db, a, '2024-03-05', 'manual_required')
    run(db, a, '2024-03-31', 'already', reward=50, evidence={'reward_confirmed': None})
    run(db, a, '2024-04-01', 'success', reward=88)
    db.commit()
    r = monthly_report(db, NOW)
    assert r['current'] == dict(days=5, success=2, failed=1, unverified=1, manual_required=1,
                                attempts=8, reward=7, known=2, unknown=3)
    assert r['previous'] == dict(ZERO, days=1, success=1, attempts=1, reward=3, known=1)
    assert r['lifetime'] == {'days': 7, 'success': 3}
    assert r['days'][0] == dict(ZERO, day='2024-03-01', days=1, failed=1, attempts=4, reward=7, known=1)
    assert r['days'][1] == dict(ZERO, day='2024-03-02', days=1, success=1, attempts=1, known=1)
    assert r['days'][-1] == dict(ZERO, day='2024-03-31', days=1, success=1, attempts=1, unknown=1)
    assert r['rankings'] == [dict(r['current'], account_id=a, name='A', site_name='AgentRouter',
                                  group_name='G', lifetime_days=7, lifetime_success=3)]
    rows = export_rows(db, NOW, start=r['start'], end=r['end'])
    assert len(rows) == 5 and [row['known'] for row in rows] == [1, 1, 0, 0, 0]
    assert rows[0] == dict(day='2024-03-01', site_key='agentrouter', site_name='AgentRouter', account_id=a,
                           name='A', group_name='G', status='failed', attempts=4, reward=7, known=1)
    assert rows[-1]['status'] == 'already' and rows[-1]['reward'] == 0
    assert PRIVATE not in repr(rows) + repr(r)


def test_site_local_labels_canonical_dates_and_latest_utc_timestamp(db):
    a = account(db)
    # The same instant is March 1 in Shanghai but February 29 in New York.
    run(db, a, None, 'already', reward=4, start=NOW)
    run(db, a, '', 'failed', site='anyrouter', provider_started_at=NOW, start=NOW + timedelta(days=1))
    run(db, a, '2024-03-01', 'failed', start=NOW - timedelta(days=3))
    older = run(db, a, '2024-03-02', 'failed')
    newer = run(db, a, '2024-03-02', 'already')
    tie = run(db, a, '2024-03-02', 'unverified')
    for day in ('2024-02-30', '2024-03-99', '2024-03-0x', '2024-03-3', '2024-03-01 ', '2024-03-01 00:00:00'):
        run(db, a, day, reward=90)
    # Offsets must be normalised, including microseconds. A final tie prefers
    # the larger id, not the entry with the lexically later timestamp string.
    db.connection().exec_driver_sql('UPDATE run_logs SET finished_at = ? WHERE id = ?', [
        ('2024-03-03T12:00:00.000001+08:00', older), ('2024-03-03T04:00:00.000002Z', newer),
        ('2024-03-02T23:00:00.000002-05:00', tie)])
    db.commit()
    rows = export_rows(db, NOW, start='2024-02-01', end='2024-03-31')
    assert [(row['day'], row['site_key'], row['status'], row['attempts']) for row in rows] == [
        ('2024-02-29', 'anyrouter', 'failed', 1), ('2024-03-01', 'agentrouter', 'already', 2),
        ('2024-03-02', 'agentrouter', 'unverified', 3)]
    r = monthly_report(db, NOW)
    assert r['current']['reward'] == 4 and r['lifetime'] == {'days': 3, 'success': 1}
    assert r['previous']['failed'] == 1
    assert monthly_report(db, NOW, site_key='anyrouter')['current']['failed'] == 1


def test_migrated_account_anonymous_groups_multiple_sites_and_stable_sort(db):
    a = account(db, name='repeated', group='G', site='anyrouter')
    b = account(db, name='repeated', group='G')
    c = account(db, name='C')
    d = account(db, name='history-only')
    run(db, a, '2023-03-01', 'failed')
    run(db, a, '2024-03-01', reward=8)
    run(db, a, '2024-03-01', site='anyrouter', reward=1)
    run(db, a, '2024-03-02', site='anyrouter', status='failed')
    run(db, b, '2024-03-01', reward=3)
    run(db, c, '2024-03-01', 'unverified')
    run(db, d, '2023-03-01', reward=42)
    db.commit()
    r = monthly_report(db, NOW)
    assert r['total'] == 4 and r['lifetime'] == {'days': 7, 'success': 4}
    assert [(row['account_id'], row['site_name'], row['reward']) for row in r['rankings']] == [
        (a, 'AgentRouter', 8), (b, 'AgentRouter', 3), (a, 'AnyRouter', 1), (c, 'AgentRouter', 0)]
    assert monthly_report(db, NOW, order='reliability')['rankings'][0]['account_id'] == c
    assert [(row['name'], row['days'], row['reward'], row['lifetime_days'], row['lifetime_success'])
            for row in monthly_report(db, NOW, dimension='site')['rankings']] == [
                ('AgentRouter', 3, 11, 5, 3), ('AnyRouter', 2, 1, 2, 1)]
    assert [(row['name'], row['reward'], row['lifetime_days'], row['lifetime_success'])
            for row in monthly_report(db, NOW, dimension='group')['rankings']] == [('G', 12, 5, 3), ('', 0, 2, 1)]
    selected = monthly_report(db, NOW, month='2024-03', site_key='anyrouter')
    assert selected['total'] == 1 and selected['lifetime'] == {'days': 2, 'success': 1}
    assert selected['current']['reward'] == 1
    rows = export_rows(db, NOW, start='2024-03-01', end='2024-03-01')
    assert [(x['site_key'], x['account_id']) for x in rows] == [('agentrouter', a), ('agentrouter', b),
                                                              ('agentrouter', c), ('anyrouter', a)]
    assert export_rows(db, NOW, start='2024-03-01', end='2024-03-01', site_key='anyrouter') == [rows[-1]]


def test_malformed_state_and_bad_money_cannot_leak_into_results(db):
    a = account(db)
    run(db, a, '2024-03-01', PRIVATE, reward=91)
    run(db, a, '2024-03-02', reward=-9, evidence={'reward_confirmed': 10})
    run(db, a, '2024-03-03', reward=float('inf'), evidence={'reward_confirmed': 10})
    bad = run(db, a, '2024-03-04', reward=10)
    db.connection().exec_driver_sql('UPDATE run_logs SET evidence=? WHERE id=?', ('broken{' + PRIVATE, bad))
    db.commit()
    rows = export_rows(db, NOW, start='2024-03-01', end='2024-03-04')
    assert rows[0]['status'] == 'unknown' and [row['known'] for row in rows] == [0, 1, 1, 0]
    assert [x['reward'] for x in rows] == [0, 0, 0, 0]
    r = monthly_report(db, NOW)
    assert r['current'] == dict(ZERO, days=4, success=3, attempts=4, known=2, unknown=2)
    assert PRIVATE not in repr(r) + repr(rows)


@pytest.mark.parametrize('day_a,day_b', [('2024-03-01', '2024-03-01'), ('2024-03-01', '2024-03-02'),
                                          ('2024-02-01', '2024-02-29')])
def test_finite_increments_aggregating_to_infinity_are_not_displayed(db, day_a, day_b):
    a = account(db)
    run(db, a, day_a, reward=1e308)
    run(db, a, day_b, reward=1e308)
    db.commit()
    with pytest.raises(SafeUserError) as error:
        monthly_report(db, NOW)
    assert error.value.code == 'report_overflow'
    if day_a == day_b:
        with pytest.raises(SafeUserError) as error:
            export_rows(db, NOW, start=day_a, end=day_b)
        assert error.value.code == 'report_overflow'


def test_paged_order_clamping_and_reliability_include_prior_history(db):
    for i in range(41):
        identifier = account(db, name='same')
        run(db, identifier, '2024-03-01', reward=1)
        if i == 40:
            run(db, identifier, '2022-01-01', status='failed')
        elif i == 39:
            run(db, identifier, '2022-01-01', status='success')
        run(db, identifier, '2024-04-01', status='failed')
    db.commit()
    low = monthly_report(db, NOW, order='reliability')
    assert low['total'] == 41 and len(low['rankings']) == 20 and low['pages'] == 3
    assert (low['rankings'][0]['account_id'], low['rankings'][0]['lifetime_success']) == (41, 1)
    assert low['rankings'][0]['lifetime_days'] == 2
    assert [r['account_id'] for r in monthly_report(db, NOW, page=2)['rankings']] == list(range(21, 41))
    last = monthly_report(db, NOW, page=1_000_000)
    assert last['page'] == 3 and [r['account_id'] for r in last['rankings']] == [41]
    assert last['current'] == low['current'] and last['lifetime'] == low['lifetime']


def test_two_reads_indexed_date_branches_and_once_only_evidence_in_range(db):
    a = account(db)
    run(db, a, '2019-12-31', reward=91)
    run(db, a, None, start=NOW - timedelta(days=180), reward=92)
    run(db, a, '2024-02-29', reward=2)
    run(db, a, '2024-03-31', reward=3)
    run(db, a, None, reward=4)
    run(db, a, '', reward=5)
    run(db, a, '2024-04-01', reward=6)
    run(db, a, '2024-03-01', site='anyrouter', reward=7)
    db.commit()
    con = db.connection()
    sqlite = con.connection.driver_connection
    calls, sql = [], []

    def known(proof, amount, status):
        calls.append(amount)
        return reward_is_known(proof, amount, status)

    def capture(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith(('SELECT', 'WITH')):
            sql.append((statement, params))

    sqlite.create_function('checkin_reward_known', 3, known, deterministic=True)
    event.listen(con, 'before_cursor_execute', capture)
    try:
        r = monthly_report(db, NOW, site_key='agentrouter')
        assert r['current']['reward'] == 12 and r['previous']['reward'] == 2
        assert r['lifetime'] == {'days': 5, 'success': 5}
        assert sorted(calls) == [2, 3, 4, 5] and len(sql) == 2
        calls.clear()
        rows = export_rows(db, NOW, site_key='agentrouter', start=r['start'], end=r['end'])
        assert len(rows) == 2 and len(sql) == 4 and sorted(calls) == [3, 4, 5]
        for statement, params in sql[1::2]:
            plan = [row[3] for row in con.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, params)]
            assert sum('SEARCH r USING INDEX ix_runs_site_day_account' in step for step in plan) >= 3, plan
            assert not any(field in statement.lower() for field in ('secret_cipher', 'traces', 'domain_used', 'message',
                                                                     'balance_before', 'proxy', 'note', 'api_user'))
    finally:
        event.remove(con, 'before_cursor_execute', capture)
        sqlite.create_function('checkin_reward_known', 3, reward_is_known, deterministic=True)


def test_wal_snapshot_does_not_mix_site_list_and_later_committed_runs(db):
    identifier = account(db)
    run(db, identifier, '2024-03-01', reward=1)
    db.commit()
    connection = db.connection()
    wrote = []

    def append_after_metadata(conn, cursor, statement, params, context, many):
        if not wrote and statement.lstrip().upper().startswith('SELECT'):
            with Session(db.get_bind()) as other:
                run(other, identifier, '2024-03-02', reward=2)
                other.commit()
                wrote.append(True)

    event.listen(connection, 'after_cursor_execute', append_after_metadata)
    try:
        report = monthly_report(db, NOW)
        assert wrote == [True] and report['current']['reward'] == 1
        assert len(export_rows(db, NOW, start='2024-03-01', end='2024-03-02')) == 1
    finally:
        event.remove(connection, 'after_cursor_execute', append_after_metadata)
    db.rollback()
    assert monthly_report(db, NOW)['current']['reward'] == 3


def test_export_exactly_ten_thousand_account_days_not_attempts_then_refuse(db):
    # A dense fixture; use a single bulk insert to avoid ORM population costs.
    identifiers = [account(db, name=str(n)) for n in range(100)]
    first = datetime(2024, 1, 1, tzinfo=UTC)
    days = [(first + timedelta(days=n)).date().isoformat() for n in range(100)]
    db.connection().execute(RunLogModel.__table__.insert(), [
        {'account_id': identifier, 'site_key': 'agentrouter', 'status': 'success', 'business_date': day,
         'message': '', 'trigger': 'manual', 'domain_used': '', 'reward': 1.0, 'balance_delta': 0.0, 'usage': 0.0,
         'traces': [], 'evidence': {}, 'started_at': NOW, 'created_at': NOW}
        for day in days for identifier in identifiers])
    run(db, identifiers[0], days[0], 'failed')
    db.commit()
    rows = export_rows(db, NOW, start=days[0], end=days[-1])
    assert len(rows) == 10000 and rows[0]['attempts'] == 2
    assert rows[-1]['account_id'] == identifiers[-1] and rows[-1]['day'] == days[-1]
    run(db, identifiers[0], days[-1], site='anyrouter')
    db.commit()
    with pytest.raises(SafeUserError) as error:
        export_rows(db, NOW, start=days[0], end=days[-1])
    assert error.value.code == 'report_export_limit'
