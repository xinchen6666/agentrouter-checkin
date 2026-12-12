"""Persistent cron scheduling, site-local dates and bounded retries (D-01/D-06/D-12)."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from itertools import batched
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import or_
from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.infra.db import begin_immediate, run_db_job, session_factory as default_session_factory
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, SiteSpec

logger = logging.getLogger(__name__)
SessionFactory = Callable[[], Session]
Clock = Callable[[], datetime]
BEIJING = ZoneInfo("Asia/Shanghai")


class Runner(Protocol):
    async def execute(self, account_id: int, trigger: str = "manual") -> CheckinOutcome | str: ...


def as_utc(value: datetime) -> datetime:
    """D-01: SQLite-naive timestamps mean UTC, never the server's local zone."""
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)


def get_account_site(session: Session, account: AccountModel) -> SiteModel:
    """[DECISION] site_id is authoritative; legacy site_key remains supported."""
    site = session.get(SiteModel, account.site_id) if account.site_id is not None else None
    if site is None and account.site_key:
        site = session.exec(select(SiteModel).where(SiteModel.key == account.site_key)).first()
    if site is None:
        raise LookupError("Account site not found")
    return site


def site_today(site: SiteSpec | SiteModel, now: datetime) -> str:
    """D-01: success and retry suppression use the site's calendar date."""
    return as_utc(now).astimezone(ZoneInfo(site.timezone)).date().isoformat()


def site_day_bounds(site: SiteSpec | SiteModel, now: datetime) -> tuple[datetime, datetime]:
    local = as_utc(now).astimezone(ZoneInfo(site.timezone))
    start = datetime.combine(local.date(), time.min, local.tzinfo)
    end = datetime.combine(local.date() + timedelta(days=1), time.min, local.tzinfo)
    return start.astimezone(UTC), end.astimezone(UTC)


def avoid_peak(value: datetime) -> datetime:
    """D-12: move the inclusive ±10 minute Beijing peak windows forward."""
    local = as_utc(value).astimezone(BEIJING)
    for hour in (10, 19):
        peak = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        if peak - timedelta(minutes=10) <= local <= peak + timedelta(minutes=10):
            local = peak + timedelta(minutes=10, seconds=1)
    return local.astimezone(UTC)


def validate_cron(expression: str) -> None:
    """[DECISION] accept standard five-field cron only, including DST-aware croniter."""
    if not isinstance(expression, str) or len(expression.split()) != 5 or not croniter.is_valid(expression):
        raise SafeUserError("invalid_cron", "Invalid five-field cron expression")


def next_run_time(
    account: AccountModel,
    site: SiteSpec | SiteModel,
    now: datetime,
    *,
    rng: Any = random,
    tomorrow: bool = False,
) -> datetime:
    """D-01/D-12: local cron → jitter → peak avoidance → persistent UTC.

    D-06: ``tomorrow`` excludes every remaining occurrence of the local day.
    """
    validate_cron(account.cron_expr)
    local = as_utc(now).astimezone(ZoneInfo(site.timezone))
    if tomorrow:
        midnight = datetime.combine(local.date() + timedelta(days=1), time.min, local.tzinfo)
        local = midnight - timedelta(microseconds=1)
    scheduled = croniter(account.cron_expr, local).get_next(datetime)
    delay = rng.randint(0, max(0, int(account.jitter_seconds)))
    return avoid_peak(scheduled + timedelta(seconds=delay))


def has_cron_today(account: AccountModel, site: SiteSpec | SiteModel, now: datetime) -> bool:
    """D-01: catchup starts only after an occurrence on this site's date."""
    local = as_utc(now).astimezone(ZoneInfo(site.timezone))
    validate_cron(account.cron_expr)
    previous = croniter(account.cron_expr, local + timedelta(microseconds=1)).get_prev(datetime)
    return previous.date() == local.date() and previous <= local


def _today_history(
    session: Session, days: dict[str, tuple[str, datetime, datetime]],
) -> tuple[set[tuple[int, str]], dict[tuple[int, str], datetime]]:
    """Read each site's day once, not an account's whole history per tick."""
    blocked: set[tuple[int, str]] = set()
    latest: dict[tuple[int, str], datetime] = {}
    run = RunLogModel
    # Keep SQL expression depth and bind count bounded even with many sites.
    # Explicit business dates win; only undated legacy rows use UTC bounds.
    for group in batched(days.items(), 100):
        filters = []
        for site_key, (today, start, end) in group:
            site = run.site_key == site_key
            filters.append(site & (run.business_date == today))
            legacy = site & (run.started_at >= start) & (run.started_at < end)
            filters.extend((legacy & run.business_date.is_(None), legacy & (run.business_date == "")))
        query = (select(run.account_id, run.site_key, run.status, run.evidence, run.started_at, run.finished_at)
                 .where(or_(*filters)).order_by(run.started_at.desc(), run.id.desc()))
        for identifier, site_key, status, evidence, started, finished in session.exec(query):
            key = (identifier, site_key)
            latest.setdefault(key, finished or started)
            # A later manual failure must not erase an earlier uncertain write.
            if status == CheckinStatus.UNVERIFIED.value or evidence.get("write_timeout"):
                blocked.add(key)
    return blocked, latest


class CheckinScheduler:
    """D-01/D-06/D-12: single-process scheduler with durable next_run_at.

    [DECISION] retry FAILED twice, after 5 and 15 minutes, only on the same
    site-local day. Any UNVERIFIED or write-timeout run blocks automatic retries
    for that day. The third FAILED is held by the runner. No provider is called
    directly here: every trigger goes through runner.execute.
    """

    def __init__(
        self,
        session_factory: SessionFactory = default_session_factory,
        runner: Runner | None = None,
        *,
        clock: Clock | None = None,
        tick_interval: float = 15,
        rng: Any = random,
        retry_delays: tuple[float, ...] = (300, 900),
    ) -> None:
        if runner is None:
            raise ValueError("A check-in runner is required")
        if tick_interval <= 0 or any(delay <= 0 for delay in retry_delays):
            raise ValueError("Scheduler intervals must be positive")
        self.session_factory = session_factory
        self.runner = runner
        self.clock = clock or (lambda: datetime.now(UTC))
        self.tick_interval = tick_interval
        self.rng = rng
        self.retry_delays = retry_delays
        self._task: asyncio.Task[None] | None = None
        self._inflight: dict[int, asyncio.Task[Any]] = {}
        self._stop = asyncio.Event()
        self._tick_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not self.running:
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="checkin-scheduler")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        tasks = tuple(self._inflight.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight.clear()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                # D-07: never include a database/provider exception's text.
                logger.warning("Scheduler tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.tick_interval)
            except TimeoutError:
                pass

    def reschedule_account(self, account_id: int) -> datetime:
        """Persist a changed cron immediately; restart uses the same timestamp."""
        with self.session_factory() as session:
            account = session.get(AccountModel, account_id)
            if account is None:
                raise LookupError("Account not found")
            spec = get_account_site(session, account).to_spec()
            account.next_run_at = next_run_time(account, spec, self.clock(), rng=self.rng)
            account.updated_at = as_utc(self.clock())
            session.add(account)
            session.commit()
            return as_utc(account.next_run_at)

    def _plan_account(self, account: AccountModel, site: SiteModel, now: datetime, today: str,
                      blocked: bool, last_finished: datetime | None) -> str | None:
        due = account.next_run_at is not None and as_utc(account.next_run_at) <= now
        if account.last_success_date == today:
            if account.next_run_at is None or due:
                account.next_run_at = next_run_time(account, site, now, rng=self.rng)
            return None
        last_today = account.last_run_at is not None and site_today(site, account.last_run_at) == today
        if blocked or (last_today and account.last_status == CheckinStatus.UNVERIFIED.value):
            if account.next_run_at is None or due or site_today(site, account.next_run_at) == today:
                account.next_run_at = next_run_time(account, site, now, rng=self.rng, tomorrow=True)
            return None
        if last_today and account.last_status == CheckinStatus.FAILED.value:
            count = max(1, account.consecutive_failures)
            if count > len(self.retry_delays):
                return None
            base = as_utc(last_finished or account.last_run_at)
            retry_at = avoid_peak(base + timedelta(seconds=self.retry_delays[count - 1]))
            if site_today(site, retry_at) != today:
                if account.next_run_at is None or site_today(site, account.next_run_at) <= today:
                    account.next_run_at = next_run_time(account, site, now, rng=self.rng, tomorrow=True)
                return None
            if account.next_run_at is None or as_utc(account.next_run_at) != retry_at:
                account.next_run_at = retry_at
            return "cron" if retry_at <= now else None
        if account.next_run_at is None:
            account.next_run_at = next_run_time(account, site, now, rng=self.rng)
        scheduled_day = site_today(site, account.next_run_at)
        if due:
            if scheduled_day < today:
                if has_cron_today(account, site, now):
                    return "catchup"
                account.next_run_at = next_run_time(account, site, now, rng=self.rng)
                return None
            return "cron"
        # D-12: never bypass today's persisted jitter window with catchup.
        if not last_today and scheduled_day != today and has_cron_today(account, site, now):
            return "catchup"
        return None

    def _plan(self, inflight: frozenset[int]) -> list[tuple[int, str]]:
        recover = getattr(self.runner, "recover_expired", None)
        if recover is not None:
            recover()
        planned = []
        with self.session_factory() as session:
            # Serialize rescheduling with site/account edits. No network work or
            # awaits inside the transaction, and no ORM objects leave the worker.
            begin_immediate(session)
            now = as_utc(self.clock())
            sites = session.exec(select(SiteModel).options(load_only(
                SiteModel.id, SiteModel.key, SiteModel.enabled, SiteModel.timezone))).all()
            by_id = {site.id: site for site in sites}
            by_key = {site.key: site for site in sites}
            days = {}
            for site in sites:
                if site.enabled:
                    try:
                        days[site.key] = (site_today(site, now), *site_day_bounds(site, now))
                    except (ValueError, KeyError):
                        logger.warning("Invalid schedule timezone for site %s", site.id)
            model = AccountModel
            # A manual/Bot job may finish while the worker hands the plan back
            # to the event loop. Never plan over its live lease on stale history.
            available = (model.claim_token.is_(None) | model.running_until.is_(None) |
                         (model.running_until <= now))
            query = (select(model).where(model.enabled.is_(True), model.manual_hold.is_(False), available)
                     .options(load_only(model.id, model.site_id, model.site_key, model.cron_expr,
                                        model.jitter_seconds, model.next_run_at, model.last_success_date,
                                        model.last_run_at, model.last_status, model.consecutive_failures))
                     .order_by(model.id))
            targets, needed = [], {}
            for account in session.exec(query):
                if account.id in inflight:
                    continue
                site = by_id.get(account.site_id) or by_key.get(account.site_key)
                if site is None or site.key not in days:
                    continue
                today = days[site.key][0]
                targets.append((account, site, today))
                if account.last_success_date != today:
                    needed[site.key] = days[site.key]
            blocked, latest = _today_history(session, needed)
            for account, site, today in targets:
                key = (account.id, site.key)
                try:
                    trigger = self._plan_account(account, site, now, today, key in blocked, latest.get(key))
                    if trigger:
                        planned.append((account.id, trigger))
                except (LookupError, ValueError):
                    logger.warning("Invalid schedule for account %s", account.id)
            session.commit()
        return planned

    async def tick(self) -> list[asyncio.Task[Any]]:
        """Keep task ownership on the event loop and SQLite planning off it."""
        async with self._tick_lock:
            inflight = frozenset(self._inflight)
            planned = await run_db_job(self.session_factory, self._plan, inflight)
            if self._stop.is_set():
                return []
            tasks = []
            for account_id, trigger in planned:
                task = asyncio.create_task(self.runner.execute(account_id, trigger), name=f"checkin-{account_id}")
                self._inflight[account_id] = task
                task.add_done_callback(lambda done, key=account_id: self._finished(key, done))
                tasks.append(task)
            return tasks

    def _finished(self, account_id: int, task: asyncio.Task[Any]) -> None:
        if self._inflight.get(account_id) is task:
            self._inflight.pop(account_id, None)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Scheduled check-in failed for account %s", account_id)
