"""Bounded public projections and SQL aggregation for growing run ledgers."""
from __future__ import annotations

from datetime import datetime
from sys import float_info
from types import SimpleNamespace

from sqlalchemy import BigInteger, Integer, String, and_, case, func, select, text
from sqlmodel import Session

from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel

STATES = ("success", "failed", "unverified", "manual_required")
RUN_STATES = (*STATES, "already")
_ACCOUNT_COLUMNS = (
    "id", "site_id", "site_key", "name", "auth_type", "enabled", "cron_expr", "jitter_seconds",
    "next_run_at", "last_run_at", "last_success_date", "last_status", "manual_hold",
    "consecutive_failures", "note", "session_created_at", "proxy_override",
)
_RUN_COLUMNS = (
    "id", "account_id", "site_key", "status", "message", "trigger", "business_date",
    "provider_started_at", "domain_used", "balance_before", "balance_after", "reward",
    "balance_delta", "usage", "started_at", "finished_at",
)


def public_accounts(session: Session, account_id: int | None = None, *, attention_limit: int | None = None) -> list[SimpleNamespace]:
    query = select(*(getattr(AccountModel, name) for name in _ACCOUNT_COLUMNS),
                   (func.length(AccountModel.secret_cipher) > 0).label("has_credentials")).order_by(AccountModel.id)
    if account_id is not None:
        query = query.where(AccountModel.id == account_id)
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
        .join(AccountModel, (AccountModel.site_id == SiteModel.id) |
              (AccountModel.site_id.is_(None) & (AccountModel.site_key == SiteModel.key)))
        .group_by(SiteModel.key)).all())

    day = func.coalesce(func.nullif(RunLogModel.business_date, ""),
                        func.checkin_business_day(func.coalesce(RunLogModel.provider_started_at, RunLogModel.started_at),
                                                  func.coalesce(SiteModel.timezone, "UTC")))
    inputs = (select(RunLogModel.site_key.label("site_key"), RunLogModel.account_id.label("account_id"),
                     day.label("day"), RunLogModel.reward.label("reward"),
                     func.checkin_reward_known(RunLogModel.evidence, RunLogModel.reward, RunLogModel.status).label("known"))
              .outerjoin(SiteModel, RunLogModel.site_key == SiteModel.key)
              .cte("reward_inputs").prefix_with("MATERIALIZED"))
    credit = case((and_(inputs.c.known == 1, inputs.c.reward >= 0, inputs.c.reward <= float_info.max),
                   inputs.c.reward), else_=0.0)
    daily = (select(inputs.c.site_key, inputs.c.account_id, inputs.c.day,
                    func.max(inputs.c.known).label("known"), func.sum(credit).label("reward"))
             .group_by(inputs.c.site_key, inputs.c.account_id, inputs.c.day).cte("account_day_rewards"))
    today = func.checkin_business_day(now.isoformat(), func.coalesce(SiteModel.timezone, "UTC"))
    current_day = daily.c.day == today
    money_query = (select(daily.c.site_key,
                          func.sum(daily.c.reward).label("total_reward"),
                          func.sum(daily.c.known).label("total_reward_known"),
                          func.sum(1 - daily.c.known).label("total_reward_unknown"),
                          func.sum(case((current_day, daily.c.reward), else_=0.0)).label("reward"),
                          func.sum(case((current_day, daily.c.known), else_=0)).label("reward_known"),
                          func.sum(case((current_day, 1 - daily.c.known), else_=0)).label("reward_unknown"))
                   .outerjoin(SiteModel, daily.c.site_key == SiteModel.key).group_by(daily.c.site_key))
    money = {row["site_key"]: dict(row) for row in session.execute(money_query).mappings()}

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
    ranked = select(today_runs, func.row_number().over(
        partition_by=(today_runs.c.site_key, today_runs.c.account_id),
        order_by=(today_runs.c.state_at.desc(), today_runs.c.id.desc())).label("rank")).cte("ranked_today")
    current_account = and_(AccountModel.id == ranked.c.account_id,
                           (AccountModel.site_id == SiteModel.id) |
                           (AccountModel.site_id.is_(None) & (AccountModel.site_key == SiteModel.key)))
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
    from checkin_app.infra.query_functions import local_business_day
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
        item.update({name: value for name, value in money.get(key, {}).items() if name != "site_key"})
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
    return {**totals, **lifetime, "sites": by_site, "run_counts": run_counts, "status_basis": "latest_account_state"}
