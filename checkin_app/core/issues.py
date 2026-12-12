"""Current account issues, not a historical ledger or a queue of retries."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import case, func, or_, select
from sqlmodel import Session

from checkin_app.core.queries import SESSION_WARNING_DAYS, account_site_join, session_deadlines
from checkin_app.core.scheduler import as_utc
from checkin_app.infra.models import AccountModel as A, SiteModel as S

IssueKind = Literal['', 'hold', 'review', 'failed', 'expired', 'expiring', 'unknown']
PAGE_SIZE = 20


def expiry_state(auth_type: str, expires_at: datetime | None, now: datetime) -> str:
    """Absence of an expiry is not proof of a valid or invalid login."""
    if auth_type != 'session':
        return ''
    if expires_at is None:
        return 'unknown'
    remaining = as_utc(expires_at) - as_utc(now)
    if remaining <= timedelta(0):
        return 'expired'
    return 'expiring' if remaining <= timedelta(days=SESSION_WARNING_DAYS) else 'known'


def _snapshot(session: Session, now: datetime, *, kind: str, site_key: str, page: int, summary: bool) -> dict:
    limit = 8 if summary else PAGE_SIZE
    expired, expiring = session_deadlines(now)
    # Flags can overlap. Count accounts, never the sum of the badges. Unknown
    # expiry alone is informational and is only listed under its own filter.
    conditions = {
        'hold': A.manual_hold.is_(True),
        'review': A.last_status.in_(('manual_required', 'unverified')),
        'expired': expired,
        'failed': (A.last_status == 'failed') | (A.consecutive_failures > 0),
        'expiring': expiring,
    }
    conditions['total'] = or_(*conditions.values())
    conditions['unknown'] = (A.auth_type == 'session') & A.session_expires_at.is_(None)
    if not isinstance(kind, str) or kind == 'total' or (kind and kind not in conditions):
        raise ValueError('Invalid issue kind')
    if type(page) is not int or not 1 <= page <= 1_000_000:
        raise ValueError('Invalid issue page')
    if not isinstance(site_key, str) or (site_key and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', site_key)):
        raise ValueError('Invalid site filter')

    # Explicit BEGIN keeps the counters and the page on one SQLite WAL snapshot.
    session.connection().exec_driver_sql('BEGIN')
    sites = []
    if not summary:
        sites = session.execute(select(S.key, S.name).order_by(S.key)).mappings().all()
        if site_key and not any(site.key == site_key for site in sites):
            raise LookupError('Site not found')

    def scoped(*columns):
        query = select(*columns).select_from(A).join(S, account_site_join())
        return query.where(S.key == site_key) if site_key else query

    counts = dict(session.execute(scoped(*(
        func.count().filter(condition).label(key) for key, condition in conditions.items()
    ))).mappings().one())
    selected = kind or 'total'
    total = counts[selected]
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    rows = []
    if total:
        # A row is only ever fetched once, even when held AND expired. Earlier
        # deadlines and longer streaks take precedence within the same severity.
        severity = case((conditions['hold'], 0), (conditions['review'], 1),
                        (expired, 2), (conditions['failed'], 3), else_=4)
        query = scoped(A.id, A.name, A.group_name, A.enabled, A.manual_hold, A.last_status,
                       A.last_run_at, A.consecutive_failures, A.auth_type, A.session_expires_at,
                       S.name.label('site_name'), S.enabled.label('site_enabled'), S.timezone)
        query = (query.where(conditions[selected]).order_by(
            severity, A.session_expires_at.asc().nulls_last(), A.consecutive_failures.desc(), A.id)
            .offset((page - 1) * limit).limit(limit))
        for row in session.execute(query).mappings():
            state = expiry_state(row.auth_type, row.session_expires_at, now)
            rows.append({**row, 'session_expiry': state})
    return {'accounts': rows, 'counts': counts, 'total': total, 'page': page, 'pages': pages,
            'kind': kind, 'site_key': site_key, 'sites': sites, 'as_of': now}


def issue_summary(session: Session, now: datetime) -> dict:
    return _snapshot(session, as_utc(now), kind='', site_key='', page=1, summary=True)


def list_issues(session: Session, now: datetime, *, kind: IssueKind = '', site_key: str = '', page: int = 1) -> dict:
    return _snapshot(session, as_utc(now), kind=kind, site_key=site_key, page=page, summary=False)
