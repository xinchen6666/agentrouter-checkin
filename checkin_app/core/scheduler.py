"""Persistent cron scheduling, site-local dates and bounded retries (D-01/D-06/D-12)."""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.infra.db import session_factory as default_session_factory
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


def site_today(site: SiteSpec, now: datetime) -> str:
    """D-01: success and retry suppression use the site's calendar date."""
    return as_utc(now).astimezone(ZoneInfo(site.timezone)).date().isoformat()


def site_day_bounds(site: SiteSpec, now: datetime) -> tuple[datetime, datetime]:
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
    site: SiteSpec,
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


def has_cron_today(account: AccountModel, site: SiteSpec, now: datetime) -> bool:
    """D-01: catchup starts only after an occurrence on this site's date."""
    local = as_utc(now).astimezone(ZoneInfo(site.timezone))
    validate_cron(account.cron_expr)
    previous = croniter(account.cron_expr, local + timedelta(microseconds=1)).get_prev(datetime)
    return previous.date() == local.date() and previous <= local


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

    async def tick(self) -> list[asyncio.Task[Any]]:
        """Plan a tick and return started tasks; callers may await them in tests.

        Planning holds no session across await/provider work. The runner's DB
        claim resolves races with manual/Bot calls; _inflight avoids local churn.
        """
        async with self._tick_lock:
            recover = getattr(self.runner, "recover_expired", None)
            if recover is not None:
                recover()
            now = as_utc(self.clock())
            planned: list[tuple[int, str]] = []
            with self.session_factory() as session:
                accounts = session.exec(
                    select(AccountModel)
                    .where(AccountModel.enabled == True, AccountModel.manual_hold == False)  # noqa: E712
                    .order_by(AccountModel.id)
                ).all()
                for account in accounts:
                    if account.id is None or account.id in self._inflight:
                        continue
                    try:
                        site = get_account_site(session, account)
                        if not site.enabled:
                            continue
                        spec = site.to_spec()
                        today = site_today(spec, now)
                        due = account.next_run_at is not None and as_utc(account.next_run_at) <= now
                        if account.last_success_date == today:
                            if account.next_run_at is None or due:
                                account.next_run_at = next_run_time(account, spec, now, rng=self.rng)
                                session.add(account)
                            continue
                        start, end = site_day_bounds(spec, now)
                        day_runs = session.exec(
                            select(RunLogModel)
                            .where(RunLogModel.account_id == account.id, RunLogModel.site_key == spec.key, ((RunLogModel.business_date == today) | ((RunLogModel.business_date == None) & (RunLogModel.started_at >= start) & (RunLogModel.started_at < end))))
                            .order_by(RunLogModel.started_at.desc(), RunLogModel.id.desc())
                        ).all()
                        # D-06: a later manual failure must not erase an earlier
                        # uncertain write's same-day retry prohibition.
                        blocked_today = any(
                            run.status == CheckinStatus.UNVERIFIED.value or bool(run.evidence.get("write_timeout"))
                            for run in day_runs
                        )
                        last_today = account.last_run_at is not None and site_today(spec, account.last_run_at) == today
                        blocked_today = blocked_today or (last_today and account.last_status == CheckinStatus.UNVERIFIED.value)
                        if blocked_today:
                            if account.next_run_at is None or site_today(spec, account.next_run_at) == today or due:
                                account.next_run_at = next_run_time(account, spec, now, rng=self.rng, tomorrow=True)
                                session.add(account)
                            continue
                        if last_today and account.last_status == CheckinStatus.FAILED.value:
                            count = max(1, account.consecutive_failures)
                            if count > len(self.retry_delays):
                                continue
                            last_finished = (day_runs[0].finished_at or day_runs[0].started_at) if day_runs else account.last_run_at
                            retry_at = avoid_peak(as_utc(last_finished) + timedelta(seconds=self.retry_delays[count - 1]))
                            if site_today(spec, retry_at) != today:
                                account.next_run_at = next_run_time(account, spec, now, rng=self.rng, tomorrow=True)
                                session.add(account)
                                continue
                            account.next_run_at = retry_at
                            session.add(account)
                            if retry_at <= now:
                                planned.append((account.id, "cron"))
                            continue
                        if account.next_run_at is None:
                            account.next_run_at = next_run_time(account, spec, now, rng=self.rng)
                            session.add(account)
                        if due:
                            # A missed earlier calendar day is a restart catchup.
                            source = "catchup" if site_today(spec, account.next_run_at) < today else "cron"
                            if source == "catchup" and not has_cron_today(account, spec, now):
                                account.next_run_at = next_run_time(account, spec, now, rng=self.rng)
                                session.add(account)
                                continue
                            planned.append((account.id, source))
                        elif not last_today and has_cron_today(account, spec, now):
                            # D-12: honour today's persisted cron+jitter instead
                            # of letting catchup bypass a future jitter window.
                            if site_today(spec, account.next_run_at) != today:
                                planned.append((account.id, "catchup"))
                    except (LookupError, ValueError, KeyError):
                        # [DECISION] invalid config is skipped without crashing
                        # unrelated accounts; Web validation prevents new cases.
                        logger.warning("Invalid schedule for account %s", account.id)
                session.commit()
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
