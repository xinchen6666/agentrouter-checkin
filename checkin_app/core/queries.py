"""Bounded public projections and SQL aggregation for growing run ledgers."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from sys import float_info
from time import monotonic
from types import SimpleNamespace

from sqlalchemy import BigInteger, Integer, String, and_, case, func, select, text
from sqlmodel import Session

from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.infra.query_functions import local_business_day

_STATS_CACHE_KEY = "checkin_stats_snapshot"
_STATS_TTL_SECONDS = 120
_TREND_DAYS = 30

STATES = ("success", "failed", "unverified", "manual_required")
RUN_STATES = (*STATES, "already")
_ACCOUNT_COLUMNS = (
    "id", "site_id", "site_key", "name", "auth_type", "enabled", "cron_expr", "jitter_seconds",
    "next_run_at", "last_run_at", "last_success_date", "last_status", "manual_hold",
    "consecutive_failures", "note", "group_name", "tags", "session_created_at", "session_expires_at",
    "proxy_override", "created_at", "selection_revision",
)
_RUN_COLUMNS = (
    "id", "account_id", "site_key", "status", "message", "trigger", "business_date",
    "provider_started_at", "domain_used", "balance_before", "balance_after", "reward",
    "balance_delta", "usage", "started_at", "finished_at",
)


def account_site_join():
    return (AccountModel.site_id == SiteModel.id) | (
        AccountModel.site_id.is_(None) & (AccountModel.site_key == SiteModel.key))


def _ranked_today(now: datetime):
    """Common source for the overview counts and exact account drill-down."""
    # SQLite may reverse a normal sites/run_logs JOIN to satisfy the window's
    # ordering, silently scanning the full run index on an unanalysed database.
    # CROSS JOIN fixes sites as the outer loop; split NULL/empty legacy dates so
    # every branch SEARCHes the native (site_key, business_date, ...) index.
    # All interpolated fragments below are constants. The clock remains bound,
    # and three branches do not grow toward SQLite's compound-select site limit.
    projection = (
        "run_logs.id, run_logs.site_key, run_logs.account_id, run_logs.status, "
        "checkin_utc_epoch(coalesce(run_logs.finished_at, run_logs.provider_started_at, "
        "run_logs.started_at)) AS state_at"
    )
    zone = "coalesce(sites.timezone, 'UTC')"
    current = f"checkin_business_day(:current_time, {zone})"
    legacy_day = f"checkin_business_day(coalesce(run_logs.provider_started_at, run_logs.started_at), {zone})"
    predicates = (
        f"run_logs.business_date = {current}",
        f"run_logs.business_date IS NULL AND {legacy_day} = {current}",
        f"run_logs.business_date = '' AND {legacy_day} = {current}",
    )
    today_sql = "\nUNION ALL\n".join(
        f"SELECT {projection} FROM sites CROSS JOIN run_logs "
        f"WHERE run_logs.site_key = sites.key AND {predicate}"
        for predicate in predicates
    )
    today_runs = (text(today_sql).bindparams(current_time=now.isoformat())
                  .columns(id=Integer(), site_key=String(), account_id=Integer(),
                           status=String(), state_at=BigInteger()).cte("today_runs"))
    return select(today_runs, func.row_number().over(
        partition_by=(today_runs.c.site_key, today_runs.c.account_id),
        order_by=(today_runs.c.state_at.desc(), today_runs.c.id.desc())).label("rank")).cte("ranked_today")


def public_accounts(session: Session, account_id: int | None = None, *, attention_limit: int | None = None,
                    today_filter: tuple[str, datetime] | None = None) -> list[SimpleNamespace]:
    query = select(*(getattr(AccountModel, name) for name in _ACCOUNT_COLUMNS),
                   (func.length(AccountModel.secret_cipher) > 0).label("has_credentials")).order_by(AccountModel.id)
    if account_id is not None:
        query = query.where(AccountModel.id == account_id)
    if today_filter is not None:
        status, now = today_filter
        if status not in (*STATES, "not_run"):
            raise ValueError("Invalid dashboard status")
        ranked = _ranked_today(now)
        query = query.join(SiteModel, account_site_join()).outerjoin(ranked, and_(
            ranked.c.account_id == AccountModel.id, ranked.c.site_key == SiteModel.key, ranked.c.rank == 1))
        if status == "not_run":
            query = query.where(ranked.c.id.is_(None))
        elif status == "success":
            query = query.where(ranked.c.status.in_(("success", "already")))
        else:
            query = query.where(ranked.c.status == status)
    if attention_limit is not None:
        query = query.where(AccountModel.manual_hold.is_(True) |
                            AccountModel.last_status.in_(("failed", "unverified", "manual_required"))).limit(attention_limit)
    return [SimpleNamespace(**row, secret_cipher=row["has_credentials"]) for row in session.execute(query).mappings()]


def latest_public_runs(session: Session, account_ids: list[int]) -> dict[int, SimpleNamespace]:
    if not account_ids:
        return {}
    # App/migration timestamps use SQLAlchemy's canonical UTC storage. A covering
    # account/latest index permits one bounded lookup per account in one statement.
    # Full evidence/traces are deliberately fetched only by the history API.
    latest_id = (select(RunLogModel.id).where(RunLogModel.account_id == AccountModel.id)
                 .order_by(RunLogModel.started_at.desc(), RunLogModel.id.desc()).limit(1)
                 .correlate(AccountModel).scalar_subquery())
    query = (select(*(getattr(RunLogModel, name) for name in _RUN_COLUMNS),
                    func.checkin_reward_known(RunLogModel.evidence, RunLogModel.reward, RunLogModel.status).label("reward_known"))
             .join(AccountModel, RunLogModel.id == latest_id).where(AccountModel.id.in_(account_ids)))
    return {row["account_id"]: SimpleNamespace(**{**row, "reward_known": bool(row["reward_known"])}, evidence={}, traces=[])
            for row in session.execute(query).mappings()}


def cached_stats(session: Session, now: datetime) -> dict:
    """One public snapshot per pooled SQLite connection, never a global ledger.

    SQLite's data_version detects commits by *other* connections (including
    external maintenance). total_changes covers this connection's own writes.
    Neither counter can be compared across connections, hence Connection.info.
    """
    connection = session.connection()
    db = connection.connection.driver_connection
    if db.in_transaction or session.new or session.dirty or session.deleted:
        # Never publish an uncommitted snapshot or hide a caller's own edits.
        return aggregate_stats(session, now)
    version = (connection.exec_driver_sql("PRAGMA main.data_version").scalar_one(), db.total_changes)
    cached = connection.info.get(_STATS_CACHE_KEY)
    if cached is not None:
        previous, expires, stats = cached
        if previous == version and monotonic() < expires and all(
            site["date"] == local_business_day(now.isoformat(), site["timezone"])
            for site in stats["sites"].values()
        ):
            return deepcopy(stats)
    # Python's SQLite legacy mode does not begin a transaction for SELECT.
    # Pin all four reads to one WAL snapshot; the service closes this session.
    connection.exec_driver_sql("BEGIN")
    stats = aggregate_stats(session, now)
    connection.info[_STATS_CACHE_KEY] = (version, monotonic() + _STATS_TTL_SECONDS, stats)
    return deepcopy(stats)


def _confirmed_credit(inputs):
    return case((and_(inputs.c.known == 1, inputs.c.reward >= 0, inputs.c.reward <= float_info.max),
                 inputs.c.reward), else_=0.0)


SESSION_WARNING_DAYS = 7


def session_deadlines(now: datetime):
    """Shared UTC boundaries for the issue center and opt-in daily report."""
    expiry = AccountModel.session_expires_at
    session = AccountModel.auth_type == "session"
    return (session & (expiry <= now),
            session & (expiry > now) & (expiry <= now + timedelta(days=SESSION_WARNING_DAYS)))


def daily_snapshot(session: Session, now: datetime) -> dict:
    """Dashboard semantics without a lifetime scan or identifying text.

    Use all daily increments for money, but only the last result at the
    account's current site for status. The caller pins a read transaction.
    """
    expired, expiring = session_deadlines(now)
    total, past, soon = session.execute(select(
        func.count(AccountModel.id), func.count().filter(expired), func.count().filter(expiring)
    ).select_from(SiteModel).join(AccountModel, account_site_join())).one()
    ranked = _ranked_today(now)
    # LEFT JOIN pins the indexed daily rows as the outer loop. With an
    # inner join SQLite may scan the entire ledger to look up today's IDs.
    # All IDs originate in the same snapshot, so there are no missing rows.
    inputs = (select(ranked.c.site_key, ranked.c.account_id, ranked.c.status, ranked.c.rank,
                     RunLogModel.reward, func.checkin_reward_known(
                         RunLogModel.evidence, RunLogModel.reward, RunLogModel.status).label("known"))
              .outerjoin(RunLogModel, RunLogModel.id == ranked.c.id)
              .cte("digest_inputs").prefix_with("MATERIALIZED"))
    current = and_(AccountModel.id == inputs.c.account_id, account_site_join())
    latest = case((and_(inputs.c.rank == 1, AccountModel.id.is_not(None)), inputs.c.status))
    query = (select(inputs.c.account_id, func.max(latest), func.count(), func.max(inputs.c.known),
                    func.sum(_confirmed_credit(inputs)))
             .join(SiteModel, SiteModel.key == inputs.c.site_key).outerjoin(AccountModel, current)
             .group_by(inputs.c.account_id, inputs.c.site_key).order_by(inputs.c.account_id))
    result = {**dict.fromkeys(STATES, 0), "total_accounts": total, "not_run": total,
              "run_count": 0, "reward": 0.0, "reward_known": 0, "reward_unknown": 0, "attention": [],
              "session_expired": past, "session_expiring": soon}
    for identifier, status, attempts, known, credit in session.execute(query):
        result["run_count"] += attempts
        result["reward"] += credit
        result["reward_known" if known else "reward_unknown"] += 1
        if status is None:
            continue
        result["not_run"] -= 1
        if status == "already":
            status = "success"
        if status in STATES:
            result[status] += 1
            if status != "success" and len(result["attention"]) < 8:
                result["attention"].append({"id": identifier, "status": status})
    return result


def aggregate_stats(session: Session, now: datetime) -> dict:
    """Return site-sized results, not deserialised histories or account secrets.

    Lifetime money necessarily reads the reward ledger once. A materialised
    lightweight input computes JSON evidence only once per row. Today's indexed
    business-date rows and the legacy NULL/empty-date branch are then aggregated
    together, in one query, for both attempts and latest account states.
    """
    sites = session.execute(select(SiteModel.key, SiteModel.id, SiteModel.name, SiteModel.timezone)
                            .order_by(SiteModel.key)).mappings().all()
    account_counts = dict(session.execute(
        select(SiteModel.key, func.count(AccountModel.id))
        .join(AccountModel, account_site_join())
        .group_by(SiteModel.key)).all())

    day = func.coalesce(func.nullif(RunLogModel.business_date, ""),
                        func.checkin_business_day(func.coalesce(RunLogModel.provider_started_at, RunLogModel.started_at),
                                                  func.coalesce(SiteModel.timezone, "UTC")))
    inputs = (select(RunLogModel.site_key.label("site_key"), RunLogModel.account_id.label("account_id"),
                     day.label("day"), RunLogModel.reward.label("reward"),
                     func.checkin_reward_known(RunLogModel.evidence, RunLogModel.reward, RunLogModel.status).label("known"))
              .outerjoin(SiteModel, RunLogModel.site_key == SiteModel.key)
              .cte("reward_inputs").prefix_with("MATERIALIZED"))
    credit = _confirmed_credit(inputs)
    daily = (select(inputs.c.site_key, inputs.c.account_id, inputs.c.day,
                    func.max(inputs.c.known).label("known"), func.sum(credit).label("reward"))
             .group_by(inputs.c.site_key, inputs.c.account_id, inputs.c.day).cte("account_day_rewards"))
    # Bucket the same ledger, not a second copy. An older/future/undated
    # bucket contributes only to lifetime totals. Offsets are calendar days,
    # so DST and sites on opposite sides of midnight need no special cases.
    site_days = (select(SiteModel.key, func.checkin_business_day(
        now.isoformat(), func.coalesce(SiteModel.timezone, "UTC")).label("today"))
        .cte("site_days").prefix_with("MATERIALIZED"))
    age = func.julianday(site_days.c.today) - func.julianday(daily.c.day)
    bucket = case((and_(age.between(0, _TREND_DAYS - 1), daily.c.day == func.date(daily.c.day)), age))
    money_query = (select(daily.c.site_key, bucket.label("days_ago"), func.sum(daily.c.reward),
                          func.sum(daily.c.known), func.sum(1 - daily.c.known))
                   .outerjoin(site_days, daily.c.site_key == site_days.c.key)
                   .group_by(daily.c.site_key, "days_ago"))
    trend = [{"days_ago": i, "reward": 0.0, "reward_known": 0, "reward_unknown": 0}
             for i in range(_TREND_DAYS)]
    money = {}
    for key, days_ago, reward, known, unknown in session.execute(money_query):
        amounts = {"reward": reward, "reward_known": known, "reward_unknown": unknown}
        site_money = money.setdefault(key, {"total_reward": 0.0, "total_reward_known": 0, "total_reward_unknown": 0})
        for field, amount in amounts.items():
            site_money["total_" + field] += amount
            if days_ago is not None:
                trend[int(days_ago)][field] += amount
        if days_ago == 0:
            site_money.update(amounts)

    ranked = _ranked_today(now)
    current_account = and_(AccountModel.id == ranked.c.account_id, account_site_join())
    counts_query = (select(ranked.c.site_key, ranked.c.status, func.count().label("attempts"),
                           func.sum(case((and_(ranked.c.rank == 1, AccountModel.id.is_not(None)), 1), else_=0)).label("latest"))
                    .join(SiteModel, SiteModel.key == ranked.c.site_key).outerjoin(AccountModel, current_account)
                    .group_by(ranked.c.site_key, ranked.c.status))
    attempts, state_counts = {}, {}
    for key, status, attempt_count, latest_count in session.execute(counts_query):
        attempts.setdefault(key, {})[status] = attempt_count
        if latest_count:
            state_counts.setdefault(key, {})[status] = latest_count

    totals = {**dict.fromkeys(STATES, 0), "reward": 0.0, "reward_known": 0, "reward_unknown": 0,
              "run_count": 0, "total_accounts": 0, "not_run": 0}
    run_counts = dict.fromkeys(RUN_STATES, 0)
    by_site = {}
    for site in sites:
        key = site["key"]
        count = state_counts.get(key, {})
        total_accounts = account_counts.get(key, 0)
        item = {"site_key": key, "site_name": site["name"], "timezone": site["timezone"],
                "date": local_business_day(now.isoformat(), site["timezone"]),
                **dict.fromkeys(STATES, 0),
                "reward": 0.0, "reward_known": 0, "reward_unknown": 0,
                "total_reward": 0.0, "total_reward_known": 0, "total_reward_unknown": 0,
                "total_accounts": total_accounts, "not_run": total_accounts - sum(count.values()),
                "run_count": sum(attempts.get(key, {}).values())}
        item.update(money.get(key, {}))
        for status, number in count.items():
            status = "success" if status in {"success", "already"} else status
            if status in STATES:
                item[status] += number
        item["run_counts"] = {status: attempts.get(key, {}).get(status, 0) for status in RUN_STATES}
        for name in totals:
            totals[name] += item[name]
        for status in run_counts:
            run_counts[status] += item["run_counts"][status]
        by_site[key] = item
    lifetime = {"total_reward": float(sum((item["total_reward"] for item in money.values()), 0.0)),
                **{name: sum(item[name] for item in money.values())
                   for name in ("total_reward_known", "total_reward_unknown")}}
    # A shared calendar label would be misleading when local dates differ.
    dates = {site["date"] for site in by_site.values() if site["date"]}
    common = date.fromisoformat(dates.pop()) if len(dates) == 1 else None
    for point in trend:
        point["date"] = (common - timedelta(days=point["days_ago"])).isoformat() if common else None
    return {**totals, **lifetime, "sites": by_site, "run_counts": run_counts,
            "status_basis": "latest_account_state", "reward_trend": trend[::-1]}
