"""Read-only reports over site-local account days, not account scheduling state."""
from __future__ import annotations

import math
import re
from calendar import monthrange
from datetime import date, datetime, timedelta
from sys import float_info
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlmodel import Session

from checkin_app.core.errors import SafeUserError
from checkin_app.core.scheduler import as_utc
from checkin_app.infra.models import SiteModel

PAGE_SIZE = 20
EXPORT_LIMIT = 10_000
_MONTH = re.compile(r'[0-9]{4}-[0-9]{2}')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_METRICS = ('days', 'success', 'failed', 'unverified', 'manual_required', 'attempts', 'reward', 'known', 'unknown')


def _sites(session: Session, site_key: str) -> tuple[list[dict], str]:
    if not isinstance(site_key, str) or (site_key and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', site_key)):
        raise SafeUserError('invalid_report')
    # SQLite legacy mode does not start a transaction for SELECT. Pin one WAL
    # snapshot before reading site metadata; never commit a caller's transaction.
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN')
    sites = []
    zone = 'Asia/Shanghai' if not site_key else None
    query = select(SiteModel.key, SiteModel.name, SiteModel.timezone).order_by(SiteModel.key)
    for key, name, timezone in session.execute(query):
        sites.append({'key': key, 'name': name})
        if site_key and site_key == key:
            zone = timezone or 'UTC'
    if zone is None:
        raise LookupError('Site not found')
    return sites, zone


def _date(value: str) -> date:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise SafeUserError('invalid_report')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise SafeUserError('invalid_report') from None


def monthly_report(session: Session, now: datetime, *, month: str = '', site_key: str = '',
                   dimension: str = 'account', order: str = 'reward', page: int = 1) -> dict:
    """Return the selected calendar month, comparison, history and one ranked page."""
    if (not isinstance(month, str) or (month and not _MONTH.fullmatch(month))
            or dimension not in ('account', 'site', 'group') or order not in ('reward', 'reliability')
            or type(page) is not int or not 1 <= page <= 1_000_000):
        raise SafeUserError('invalid_report')
    sites, zone = _sites(session, site_key)
    if not month:
        try:
            month = as_utc(now).astimezone(ZoneInfo(zone)).date().isoformat()[:7]
        except (KeyError, ValueError, OverflowError):
            raise SafeUserError('invalid_report') from None
    if not '1970-01' <= month <= '9998-12':
        raise SafeUserError('invalid_report')
    first = _date(month + '-01')
    last = first.replace(day=monthrange(first.year, first.month)[1])
    prior = (first - timedelta(days=1)).replace(day=1)
    following = last + timedelta(days=1)
    data = _monthly_rows(session, site_key, first, last, prior, dimension, order, page)
    return {
        'month': month, 'start': first.isoformat(), 'end': last.isoformat(),
        'previous_month': prior.isoformat()[:7] if month > '1970-01' else '',
        'next_month': following.isoformat()[:7] if month < '9998-12' else '',
        'site_key': site_key, 'sites': sites, 'dimension': dimension, 'order': order, **data,
    }


def export_rows(session: Session, now: datetime, *, start: str, end: str, site_key: str = '') -> list[dict]:
    """Bounded account-day export. Explicit dates, never cut off by the clock."""
    first, last = _date(start), _date(end)
    if not 0 <= (last - first).days < 366:
        raise SafeUserError('invalid_report')
    _sites(session, site_key)
    return _export(session, site_key, start, end)


# Drive each branch from sites so that even on an unanalysed DB SQLite can
# SEARCH (site_key, business_date, account_id). Only NULL / empty labels fall
# back to the local execution date. date(..., '+0 days') normalises impossible
# dates (e.g. February 30), so a noncanonical label cannot start a new bucket.
# Keep the legacy projection narrow and evaluate its IANA conversion only once.
_DAILY = """
WITH legacy AS MATERIALIZED (
    SELECT r.id, checkin_business_day(coalesce(r.provider_started_at, r.started_at), s.timezone) AS day
    FROM sites s CROSS JOIN run_logs r
    WHERE (:site = '' OR s.key = :site) AND r.site_key = s.key AND r.business_date IS NULL
    UNION ALL
    SELECT r.id, checkin_business_day(coalesce(r.provider_started_at, r.started_at), s.timezone)
    FROM sites s CROSS JOIN run_logs r
    WHERE (:site = '' OR s.key = :site) AND r.site_key = s.key AND r.business_date = ''
), dated AS (
    SELECT r.id, r.site_key, r.account_id, r.business_date AS day, r.status,
           checkin_utc_epoch(coalesce(r.finished_at, r.provider_started_at, r.started_at)) AS state_at,
           CASE WHEN r.business_date >= :paid_since THEN r.reward END AS reward,
           CASE WHEN r.business_date >= :paid_since THEN checkin_reward_known(r.evidence, r.reward, r.status) END AS known
    FROM sites s CROSS JOIN run_logs r
    WHERE (:site = '' OR s.key = :site) AND r.site_key = s.key AND r.business_date BETWEEN :floor AND :end
      AND length(r.business_date) = 10 AND date(r.business_date, '+0 days') = r.business_date
    UNION ALL
    SELECT r.id, r.site_key, r.account_id, l.day, r.status,
           checkin_utc_epoch(coalesce(r.finished_at, r.provider_started_at, r.started_at)),
           CASE WHEN l.day >= :paid_since THEN r.reward END,
           CASE WHEN l.day >= :paid_since THEN checkin_reward_known(r.evidence, r.reward, r.status) END
    FROM legacy l CROSS JOIN run_logs r
    WHERE l.day BETWEEN :floor AND :end AND r.id = l.id
), ranked AS (
    SELECT *, row_number() OVER (
        PARTITION BY site_key, account_id, day ORDER BY state_at DESC, id DESC
    ) AS seq FROM dated
), daily AS MATERIALIZED (
    SELECT site_key, account_id, day, count(*) AS attempts,
           max(CASE WHEN seq = 1 THEN CASE WHEN status IN ('success','already','failed','unverified','manual_required')
                                         THEN status ELSE 'unknown' END END) AS status,
           max(known) AS known,
           coalesce(sum(CASE WHEN known = 1 AND reward BETWEEN 0 AND :max_float
                             THEN cast(reward AS REAL) ELSE 0.0 END), :max_float * 2) AS reward
    FROM ranked GROUP BY site_key, account_id, day
)
"""


def _check_total(value: float | None) -> None:
    # Even when every individual credit is finite, summing them may produce
    # infinity or (on some SQLite builds) NULL. Never render those as zero.
    if value is None or not math.isfinite(value):
        raise SafeUserError('report_overflow')


def _params(site_key: str, floor: str, end: str, paid_since: str) -> dict:
    return {'site': site_key, 'floor': floor, 'end': end, 'paid_since': paid_since, 'max_float': float_info.max}


def _export(session: Session, site_key: str, start: str, end: str) -> list[dict]:
    # Keep historical runs when the account has moved; only join its current
    # name / group. The historical site and the day always belong to the run.
    query = text(_DAILY + """
        SELECT d.day, d.site_key, s.name AS site_name, d.account_id, coalesce(a.name, '') AS name,
               coalesce(a.group_name, '') AS group_name, d.status, d.attempts, d.reward, d.known
        FROM daily d JOIN sites s ON s.key = d.site_key LEFT JOIN accounts a ON a.id = d.account_id
        ORDER BY d.day, d.site_key, d.account_id LIMIT :limit
    """)
    args = _params(site_key, start, end, start)
    with session.execute(query, {**args, 'limit': EXPORT_LIMIT + 1}) as result:
        rows = [dict(row) for row in result.mappings()]
    if len(rows) > EXPORT_LIMIT:
        raise SafeUserError('report_export_limit')
    for row in rows:
        _check_total(row['reward'])
    return rows


# Only these fixed SQL expressions are interpolated; all request data is bound.
_DIMENSIONS = {
    'account': ('d.site_key, d.account_id', "coalesce(a.name, '')", 'd.account_id', 's.name', "coalesce(a.group_name, '')"),
    'site': ('d.site_key', 's.name', 'NULL', 'NULL', 'NULL'),
    'group': ("coalesce(a.group_name, '')", "coalesce(a.group_name, '')", 'NULL', 'NULL', 'NULL'),
}
_ORDERS = {
    'reward': 'reward DESC, known DESC',
    'reliability': '1.0 * lifetime_success / lifetime_days ASC, lifetime_days DESC',
}


def _metrics(since: str) -> str:
    """The same counters for day, calendar month, and ranking groups."""
    return f"""
        count(*) FILTER (WHERE {since}) AS days,
        count(*) FILTER (WHERE {since} AND status IN ('success', 'already')) AS success,
        count(*) FILTER (WHERE {since} AND status = 'failed') AS failed,
        count(*) FILTER (WHERE {since} AND status = 'unverified') AS unverified,
        count(*) FILTER (WHERE {since} AND status = 'manual_required') AS manual_required,
        sum(attempts) FILTER (WHERE {since}) AS attempts,
        sum(reward) FILTER (WHERE {since}) AS reward,
        sum(known) FILTER (WHERE {since}) AS known,
        sum(1 - known) FILTER (WHERE {since}) AS unknown
    """


def _monthly_rows(session: Session, site_key: str, first: date, last: date, prior: date,
                  dimension: str, order: str, page: int) -> dict:
    # One materialised daily ledger: no second scan or evidence parse for the
    # calendar, comparison, lifetime or page. Only the two reported months
    # need reward proof. Older days contribute their final status and nothing else.
    grouping, name, account_id, site_name, group_name = _DIMENSIONS[dimension]
    query = text(_DAILY + f"""
    , totals AS (
        SELECT count(*) AS lifetime_days, count(*) FILTER (WHERE status IN ('success', 'already')) AS lifetime_success
        FROM daily
    ), calendar AS (
        SELECT CASE WHEN day < :first THEN '' ELSE day END AS label, {_metrics('1')}
        FROM daily WHERE day >= :paid_since GROUP BY label
    ), standings AS MATERIALIZED (
        SELECT {name} AS name, {account_id} AS account_id, {site_name} AS site_name, {group_name} AS group_name,
               min(d.site_key) AS site_sort, count(*) AS lifetime_days,
               count(*) FILTER (WHERE status IN ('success','already')) AS lifetime_success,
               {_metrics('d.day >= :first')}
        FROM daily d JOIN sites s ON s.key = d.site_key LEFT JOIN accounts a ON a.id = d.account_id
        GROUP BY {grouping} HAVING max(d.day) >= :first
    ), selected AS (
        SELECT * FROM standings ORDER BY {_ORDERS[order]}, name, site_sort, account_id
        LIMIT :size OFFSET min(:offset, max(0, ((SELECT count(*) FROM standings) - 1) / :size) * :size)
    )
    SELECT 'total' AS kind, (SELECT count(*) FROM standings) AS label, NULL AS name,
           NULL AS account_id, NULL AS site_name, NULL AS group_name, lifetime_days, lifetime_success,
           NULL AS days, NULL AS success, NULL AS failed, NULL AS unverified, NULL AS manual_required,
           NULL AS attempts, NULL AS reward, NULL AS known, NULL AS unknown
    FROM totals
    UNION ALL
    SELECT 'calendar', label, NULL, NULL, NULL, NULL, NULL, NULL, days, success, failed, unverified,
           manual_required, attempts, reward, known, unknown FROM calendar
    UNION ALL
    SELECT 'rank', NULL, name, account_id, site_name, group_name, lifetime_days, lifetime_success,
           days, success, failed, unverified, manual_required, attempts, reward, known, unknown FROM selected
    """)
    args = _params(site_key, '0001-01-01', last.isoformat(), prior.isoformat())
    args.update(first=first.isoformat(), size=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    days = {first.replace(day=i).isoformat(): dict.fromkeys(_METRICS, 0) for i in range(1, last.day + 1)}
    previous = dict.fromkeys(_METRICS, 0)
    rankings = []
    for row in session.execute(query, args).mappings():
        if row['kind'] != 'total':
            _check_total(row['reward'])
        if row['kind'] == 'total':
            lifetime = {'days': row['lifetime_days'], 'success': row['lifetime_success']}
            total = row['label']
        elif row['kind'] == 'calendar':
            target = days[row['label']] if row['label'] else previous
            target.update({key: row[key] for key in _METRICS})
        else:
            rankings.append({key: value for key, value in row.items() if key not in ('kind', 'label')})
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    current = {key: sum(day[key] for day in days.values()) for key in _METRICS}
    _check_total(current['reward'])
    return {'current': current, 'previous': previous, 'lifetime': lifetime, 'rankings': rankings,
            'days': [{'day': label, **data} for label, data in days.items()],
            'page': min(page, pages), 'pages': pages, 'total': total}
