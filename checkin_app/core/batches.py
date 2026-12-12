"""Accepted manual jobs run outside HTTP/Bot requests; recovery never replays.

The job ledger is deliberately not a retry queue. Only the task created by a
successful submit may execute its snapshot. Read/poll, duplicate submissions,
restart and notification retry never dispatch accounts again.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from sys import float_info
from typing import Any

from sqlalchemy import Float, and_, case, cast, func
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.queries import account_site_join
from checkin_app.core.runner import TRIGGERS
from checkin_app.core.scheduler import as_utc
from checkin_app.core.selection import parse_selection, selected_accounts
from checkin_app.infra.batches import BatchItemModel, BatchRunModel
from checkin_app.infra.db import begin_immediate
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.providers.types import CheckinOutcome

_LOG = logging.getLogger(__name__)
_TERMINAL = frozenset({"completed", "interrupted"})
_ACTIVE = ("queued", "running")
_OUTCOMES = ("success", "already", "failed", "unverified", "manual_required", "already_running",
             "manual_hold", "paused", "disabled", "site_disabled", "already_checked_in", "interrupted")
_HISTORY_SIZE, _DETAIL_SIZE = 20, 50


def _read_snapshot(session: Session) -> None:
    # sqlite3's legacy mode does not start a transaction on SELECT. Page bounds,
    # job state, totals and visible rows must all observe the same commit.
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def _pagination(page: int, total: int, size: int) -> dict:
    if type(page) is not int or page < 1:
        raise ValueError("Invalid batch page")
    # A live result can leave the filtered set between two polls.
    pages = max(1, (total + size - 1) // size)
    return {"page": min(page, pages), "pages": pages, "total": total}


def _job_query():
    # Do not load request keys or arbitrary data from a historical scope.
    job = BatchRunModel
    scope = case((func.json_valid(job.scope), job.scope))
    return select(job.id, job.status, job.trigger, job.created_at, job.finished_at,
                  func.json_extract(scope, "$.account_id").label("account_id"),
                  func.json_extract(scope, "$.site_key").label("site_key"),
                  func.json_type(scope, "$.selection").label("selection_type"))


def _receipt_columns():
    # Explicit public projection shared by the aggregate and detail. In
    # particular, never return saved messages, raw JSON, run IDs or balances.
    item = BatchItemModel
    data = case((func.json_valid(item.result), item.result))
    status = func.json_extract(data, "$.status")
    outcome = case((item.status.in_((*_ACTIVE, "interrupted")), item.status),
                   (status.in_(_OUTCOMES), status), else_="unverified").label("outcome")
    reward = func.json_extract(data, "$.reward")
    confirmed = and_(item.status == "completed", func.json_type(data, "$.reward_known") == "true",
                     func.json_type(data, "$.reward").in_(("integer", "real")), reward.between(0, float_info.max))
    return outcome, case((confirmed, cast(reward, Float))).label("reward")


def _public_site(key) -> str | None:
    return key if isinstance(key, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", key) else None


def _summaries(session: Session, query) -> list[dict]:
    jobs = {}
    for row in session.exec(query):
        jobs[row.id] = {"id": row.id, "status": row.status if row.status in (*_ACTIVE, *_TERMINAL) else "unknown",
                        "trigger": row.trigger if row.trigger in TRIGGERS else "unknown",
                        "account_id": row.account_id if type(row.account_id) is int and row.account_id > 0 else None,
                        "site_key": _public_site(row.site_key), "selected": row.selection_type == "text",
                        "created_at": as_utc(row.created_at),
                        "finished_at": as_utc(row.finished_at) if row.finished_at else None,
                        "total": 0, "completed": 0, "counts": {}, "reward": 0.0, "reward_known": 0}
    if not jobs:
        return []
    # Restrict the aggregation to this page before grouping. The number of
    # rows returned is bounded by jobs × public outcomes, not target count.
    outcome, reward = _receipt_columns()
    batch_id = BatchItemModel.batch_id
    groups = (select(batch_id, outcome, func.count(), func.sum(reward), func.count(reward))
              .where(batch_id.in_(list(jobs))).group_by(batch_id, "outcome"))
    for identifier, state, count, amount, known in session.exec(groups):
        job = jobs[identifier]
        job["total"] += count
        if state not in _ACTIVE:
            job["completed"] += count
        job["counts"][state] = count
        job["reward"] += amount or 0.0
        job["reward_known"] += known
    return list(jobs.values())


class BatchManager:
    def __init__(self, factory: Callable[[], Session], runner: Any, *, clock=None, max_active: int = 16) -> None:
        self.factory, self.runner = factory, runner
        self.clock = clock or (lambda: datetime.now(UTC))
        self.max_active = max_active
        self._tasks: dict[str, asyncio.Task] = {}
        self._stopping = False

    def _targets(self, session: Session, scope: dict) -> list[tuple[int, str]]:
        account_id, site_key = scope["account_id"], scope["site_key"]
        if site_key is not None and session.exec(select(SiteModel.id).where(SiteModel.key == site_key)).first() is None:
            raise LookupError("Site not found")
        # Plan a whole batch with a single, credential-free projection. Keep
        # individual paused accounts in receipts, but not site/global sweeps.
        query = (select(AccountModel.id, SiteModel.key, SiteModel.enabled)
                 .outerjoin(SiteModel, account_site_join()).order_by(AccountModel.id))
        if account_id is not None:
            query = query.where(AccountModel.id == account_id)
        else:
            query = query.where(AccountModel.enabled.is_(True), AccountModel.manual_hold.is_(False))
        targets = []
        for identifier, key, enabled in session.exec(query):
            if key is None:
                raise LookupError("Account site not found")
            if account_id is not None or (enabled and (site_key is None or key == site_key)):
                targets.append((identifier, key))
        if account_id is not None and not targets:
            raise LookupError("Account not found")
        return targets

    async def submit(self, site_key: str | None = None, trigger: str = "manual",
                     account_id: int | None = None, request_id: str | None = None, *,
                     selection: list[str] | None = None) -> dict:
        if self._stopping or trigger not in TRIGGERS:
            raise ValueError("Batch submission unavailable")
        if account_id is not None and (type(account_id) is not int or account_id < 1):
            raise ValueError("Invalid account ID")
        if site_key is not None and (not isinstance(site_key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", site_key)):
            raise ValueError("Invalid site key")
        if sum(x is not None for x in (account_id, site_key, selection)) > 1:
            raise ValueError("Choose one scope")
        request_id = uuid.uuid4().hex if request_id is None else request_id
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id):
            raise SafeUserError("invalid_operation_id", "Invalid submission ID")
        request_key = hashlib.sha256(request_id.encode("ascii")).hexdigest()
        scope = {"site_key": site_key, "account_id": account_id, "trigger": trigger}
        selected = parse_selection(selection) if selection is not None else None
        if selected is not None:
            # Canonical identity: a repeated POST observes the original job even
            # if the display order or the accounts have since changed.
            scope["selection"] = hashlib.sha256(";".join(sorted(selected.values())).encode()).hexdigest()
        with self.factory() as session:
            begin_immediate(session)
            previous = session.exec(select(BatchRunModel).where(BatchRunModel.request_key == request_key)).first()
            if previous is not None:
                if previous.scope != scope:
                    raise SafeUserError("operation_scope_conflict", "Submission ID belongs to another operation")
                job_id = previous.id
                # Release the writer before reading the original receipt.
                session.rollback()
                return self.get(job_id)
            active = session.exec(select(func.count()).select_from(BatchRunModel).where(BatchRunModel.status.in_(("queued", "running")))).one()
            if active >= self.max_active:
                raise SafeUserError("batch_capacity", "Too many active batches")
            skipped = {}
            if selected is None:
                targets = self._targets(session, scope)
            else:
                targets = []
                for account, site in selected_accounts(session, selected):
                    targets.append((account.id, site.key))
                    # Persist explicit skips at acceptance. Later resuming an
                    # account must not turn a skipped target into a queued one.
                    if account.manual_hold:
                        skipped[account.id] = "manual_hold"
                    elif not account.enabled:
                        skipped[account.id] = "disabled"
                    elif not site.enabled:
                        skipped[account.id] = "site_disabled"
            job_id = uuid.uuid4().hex
            now = as_utc(self.clock())
            queued = len(targets) > len(skipped)
            session.add(BatchRunModel(id=job_id, request_key=request_key, scope=scope, trigger=trigger,
                                      status="queued" if queued else "completed", created_at=now,
                                      finished_at=None if queued else now))
            session.flush()
            for identifier, key in targets:
                item = BatchItemModel(batch_id=job_id, account_id=identifier, site_key=key)
                if identifier in skipped:
                    item.status, item.finished_at = "completed", now
                    item.result = self._result(identifier, key, skipped[identifier])
                session.add(item)
            session.commit()
        if queued:
            task = asyncio.create_task(self._run(job_id), name="checkin-batch-" + job_id)
            self._tasks[job_id] = task
            task.add_done_callback(lambda done, identifier=job_id: self._settled(identifier, done))
        return self.get(job_id)

    def _settled(self, job_id: str, task: asyncio.Task) -> None:
        self._tasks.pop(job_id, None)
        if not task.cancelled() and task.exception() is not None:
            _LOG.warning("Batch ledger update failed; inspect run history (batch_id=%s)", job_id)

    def get(self, job_id: str) -> dict:
        with self.factory() as session:
            job = session.get(BatchRunModel, job_id)
            if job is None:
                raise LookupError("Batch not found")
            items = session.exec(select(BatchItemModel).where(BatchItemModel.batch_id == job_id).order_by(BatchItemModel.account_id)).all()
            return self._snapshot(job, items)

    @staticmethod
    def _snapshot(job: BatchRunModel, items: list[BatchItemModel]) -> dict:
        results = [dict(item.result) for item in items if item.result is not None]
        balances = [result["balance_after"]["quota"] for result in results if isinstance(result.get("balance_after"), dict)
                    and isinstance(result["balance_after"].get("quota"), (int, float)) and math.isfinite(result["balance_after"]["quota"])]
        return {"id": job.id, "status": job.status, "trigger": job.trigger, "total": len(items),
                "completed": sum(item.status in _TERMINAL for item in items), "results": results,
                "items": [{"account_id": item.account_id, "site_key": item.site_key, "status": item.status} for item in items],
                "counts": dict(Counter(result["status"] for result in results)),
                "reward": round(sum(result.get("reward", 0) for result in results), 6),
                "reward_unknown": sum(result.get("reward_known") is not True for result in results),
                "reward_known": sum(result.get("reward_known") is True for result in results),
                "balance_total": round(sum(balances), 6), "balance_known": len(balances),
                "created_at": as_utc(job.created_at), "finished_at": as_utc(job.finished_at) if job.finished_at else None}

    def list_recent(self, limit: int = 10) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid batch limit")
        with self.factory() as session:
            jobs = session.exec(select(BatchRunModel).order_by(
                BatchRunModel.created_at.desc(), BatchRunModel.id.desc()).limit(limit)).all()
            if not jobs:
                return []
            grouped: dict[str, list[BatchItemModel]] = {job.id: [] for job in jobs}
            query = select(BatchItemModel).where(BatchItemModel.batch_id.in_(list(grouped))).order_by(
                BatchItemModel.batch_id, BatchItemModel.account_id)
            for item in session.exec(query):
                grouped[item.batch_id].append(item)
            return [self._snapshot(job, grouped[job.id]) for job in jobs]

    def history(self, *, page: int = 1, status: str = "", trigger: str = "") -> dict:
        if status not in ("", *_ACTIVE, *_TERMINAL) or trigger not in ("", *TRIGGERS):
            raise ValueError("Invalid batch filter")
        filters = []
        if status:
            filters.append(BatchRunModel.status == status)
        if trigger:
            filters.append(BatchRunModel.trigger == trigger)
        with self.factory() as session:
            _read_snapshot(session)
            total = session.exec(select(func.count()).select_from(BatchRunModel).where(*filters)).one()
            paging = _pagination(page, total, _HISTORY_SIZE)
            query = (_job_query().where(*filters).order_by(BatchRunModel.created_at.desc(), BatchRunModel.id.desc())
                     .limit(_HISTORY_SIZE).offset((paging["page"] - 1) * _HISTORY_SIZE))
            jobs = _summaries(session, query) if total else []
            return {**paging, "status": status, "trigger": trigger, "jobs": jobs,
                    "live": any(job["status"] in _ACTIVE for job in jobs)}

    def detail(self, job_id: str, *, page: int = 1) -> dict:
        # IDs may be reused after deletion. Never join targets to today's
        # accounts or link a historical ID to the current account's history.
        with self.factory() as session:
            _read_snapshot(session)
            jobs = _summaries(session, _job_query().where(BatchRunModel.id == job_id))
            if not jobs:
                raise LookupError("Batch not found")
            job = jobs[0]
            paging = _pagination(page, job["total"], _DETAIL_SIZE)
            item = BatchItemModel
            query = (select(item.account_id, item.site_key, item.started_at, item.finished_at, *_receipt_columns())
                     .where(item.batch_id == job_id).order_by(item.account_id)
                     .limit(_DETAIL_SIZE).offset((paging["page"] - 1) * _DETAIL_SIZE))
            targets = [{"account_id": row.account_id, "site_key": _public_site(row.site_key), "outcome": row.outcome,
                        "reward": row.reward, "started_at": as_utc(row.started_at) if row.started_at else None,
                        "finished_at": as_utc(row.finished_at) if row.finished_at else None} for row in session.exec(query)]
            return {**paging, "job": job, "targets": targets, "live": job["status"] in _ACTIVE}

    async def wait(self, job_id: str) -> dict:
        task = self._tasks.get(job_id)
        if task is not None:
            # A disconnected observer cannot cancel the accepted execution.
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
        return self.get(job_id)

    def _mark_item(self, item_id: int, status: str, result: dict | None = None) -> None:
        with self.factory() as session:
            item = session.get(BatchItemModel, item_id)
            if item is None or item.status in _TERMINAL:
                return
            item.status = status
            if status == "running":
                item.started_at = as_utc(self.clock())
            else:
                item.result, item.finished_at = result, as_utc(self.clock())
            session.add(item)
            session.commit()

    def _result(self, identifier: int, site_key: str, outcome: Any) -> dict:
        if isinstance(outcome, CheckinOutcome):
            result = {"account_id": identifier, "site_key": site_key, "status": outcome.status.value,
                      "message": outcome.message, "reward": 0.0, "reward_known": outcome.verification.reward_confirmed is not None,
                      "balance_before": asdict(outcome.balance_before) if outcome.balance_before else None,
                      "balance_after": asdict(outcome.balance_after) if outcome.balance_after else None,
                      "balance_delta": outcome.balance_delta, "usage": outcome.usage}
            # The persisted reward is authoritative: same-day ALREADY must not
            # inflate a batch receipt merely because the provider saw old quota.
            run_id = outcome.extra.get("run_id")
            if run_id is not None:
                with self.factory() as session:
                    run = session.get(RunLogModel, run_id)
                    if run is not None and run.account_id == identifier:
                        result["run_id"], result["reward"] = run.id, run.reward
                        result["reward_known"] = run.evidence.get("reward_confirmed") is not None
            return result
        status = outcome if isinstance(outcome, str) and outcome in {"already_running", "manual_hold", "paused", "disabled", "site_disabled", "already_checked_in"} else "unverified"
        messages = {"paused": "账号已暂停或站点已停用，未执行签到。",
                    "disabled": "账号已暂停，请先恢复。", "site_disabled": "站点已停用，未执行签到。",
                    "already_running": "账号正在执行中，请稍后查看运行历史。",
                    "manual_hold": "账号需人工处理，请核查凭据和历史后显式解除人工暂停。",
                    "already_checked_in": "账号当日已签，本次未重复执行。"}
        return {"account_id": identifier, "site_key": site_key, "status": status, "reward": 0.0, "reward_known": False,
                "message": messages.get(status, "执行结果未确认，请核验运行历史；不会自动重放签到。"),
                "balance_before": None, "balance_after": None, "balance_delta": 0.0, "usage": 0.0}

    async def _run(self, job_id: str) -> None:
        groups: dict[str, list[BatchItemModel]] = defaultdict(list)
        with self.factory() as session:
            job = session.get(BatchRunModel, job_id)
            if job is None or job.status != "queued":
                return
            job.status = "running"
            queued = select(BatchItemModel).where(BatchItemModel.batch_id == job_id, BatchItemModel.status == "queued")
            for item in session.exec(queued.order_by(BatchItemModel.account_id)):
                groups[item.site_key].append(item)
            trigger = job.trigger
            session.add(job)
            session.commit()

        async def site_worker(items: list[BatchItemModel]) -> None:
            for item in items:
                self._mark_item(item.id, "running")
                try:
                    outcome = await self.runner.execute(item.account_id, trigger)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Unknown failures may follow a committed remote action. Do
                    # not retry and do not leak provider/DB exception messages.
                    outcome = "unverified"
                self._mark_item(item.id, "completed", self._result(item.account_id, item.site_key, outcome))

        workers = [asyncio.create_task(site_worker(items)) for items in groups.values()]
        try:
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            # In-flight runner cancellation performs its own uncertain-write
            # persistence. Remaining queued items are never executed on restart.
            with self.factory() as session:
                job = session.get(BatchRunModel, job_id)
                unfinished = session.exec(select(BatchItemModel).where(BatchItemModel.batch_id == job_id, BatchItemModel.status.notin_(_TERMINAL))).all()
                for item in unfinished:
                    item.status, item.finished_at = "interrupted", as_utc(self.clock())
                    item.result = self._result(item.account_id, item.site_key, "unverified")
                    item.result["status"], item.result["message"] = "interrupted", "批量任务中断，未自动重放；请检查运行历史。"
                    session.add(item)
                job.status, job.finished_at = ("interrupted" if unfinished else "completed"), as_utc(self.clock())
                session.add(job)
                session.commit()

    def recover_interrupted(self) -> None:
        """Called once after the process instance lock, before any producers."""
        with self.factory() as session:
            begin_immediate(session)
            for job in session.exec(select(BatchRunModel).where(BatchRunModel.status.in_(("queued", "running")))).all():
                if job.id in self._tasks:
                    continue
                for item in session.exec(select(BatchItemModel).where(BatchItemModel.batch_id == job.id)).all():
                    if item.status not in _TERMINAL:
                        item.status, item.finished_at = "interrupted", as_utc(self.clock())
                        item.result = self._result(item.account_id, item.site_key, "unverified")
                        item.result["status"], item.result["message"] = "interrupted", "进程重启后任务中断，未重放；请核验运行历史。"
                        session.add(item)
                job.status, job.finished_at = "interrupted", as_utc(self.clock())
                session.add(job)
            session.commit()

    async def stop(self) -> None:
        self._stopping = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self.recover_interrupted()
