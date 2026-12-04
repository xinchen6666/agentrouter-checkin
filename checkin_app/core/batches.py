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
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.runner import TRIGGERS
from checkin_app.core.scheduler import as_utc, get_account_site
from checkin_app.infra.batches import BatchItemModel, BatchRunModel
from checkin_app.infra.db import begin_immediate
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.providers.types import CheckinOutcome

_LOG = logging.getLogger(__name__)
_TERMINAL = frozenset({"completed", "interrupted"})


class BatchManager:
    def __init__(self, factory: Callable[[], Session], runner: Any, *, clock=None, max_active: int = 16) -> None:
        self.factory, self.runner = factory, runner
        self.clock = clock or (lambda: datetime.now(UTC))
        self.max_active = max_active
        self._tasks: dict[str, asyncio.Task] = {}
        self._stopping = False

    def _targets(self, session: Session, scope: dict) -> list[tuple[int, str]]:
        account_id, site_key = scope["account_id"], scope["site_key"]
        if site_key is not None and session.exec(select(SiteModel).where(SiteModel.key == site_key)).first() is None:
            raise LookupError("Site not found")
        if account_id is not None:
            account = session.get(AccountModel, account_id)
            if account is None:
                raise LookupError("Account not found")
            site = get_account_site(session, account)
            return [(account.id, site.key)]
        targets = []
        for account in session.exec(select(AccountModel).where(AccountModel.enabled == True, AccountModel.manual_hold == False).order_by(AccountModel.id)).all():  # noqa: E712
            site = get_account_site(session, account)
            if site.enabled and (site_key is None or site.key == site_key):
                targets.append((account.id, site.key))
        return targets

    async def submit(self, site_key: str | None = None, trigger: str = "manual", account_id: int | None = None, request_id: str | None = None) -> dict:
        if self._stopping or trigger not in TRIGGERS:
            raise ValueError("Batch submission unavailable")
        if account_id is not None and (type(account_id) is not int or account_id < 1):
            raise ValueError("Invalid account ID")
        if site_key is not None and (not isinstance(site_key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", site_key)):
            raise ValueError("Invalid site key")
        if account_id is not None and site_key is not None:
            raise ValueError("Choose an account or a site")
        request_id = uuid.uuid4().hex if request_id is None else request_id
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id):
            raise SafeUserError("invalid_operation_id", "Invalid submission ID")
        request_key = hashlib.sha256(request_id.encode("ascii")).hexdigest()
        scope = {"site_key": site_key, "account_id": account_id, "trigger": trigger}
        with self.factory() as session:
            begin_immediate(session)
            previous = session.exec(select(BatchRunModel).where(BatchRunModel.request_key == request_key)).first()
            if previous is not None:
                if previous.scope != scope:
                    raise SafeUserError("operation_scope_conflict", "Submission ID belongs to another operation")
                job_id = previous.id
                # Accepted, finished or interrupted: same ID never creates work.
                return self.get(job_id)
            active = session.exec(select(func.count()).select_from(BatchRunModel).where(BatchRunModel.status.in_(("queued", "running")))).one()
            if active >= self.max_active:
                raise SafeUserError("batch_capacity", "Too many active batches")
            targets = self._targets(session, scope)
            job_id = uuid.uuid4().hex
            now = as_utc(self.clock())
            session.add(BatchRunModel(id=job_id, request_key=request_key, scope=scope, trigger=trigger,
                                     status="queued" if targets else "completed", created_at=now,
                                     finished_at=None if targets else now))
            session.flush()
            for identifier, key in targets:
                session.add(BatchItemModel(batch_id=job_id, account_id=identifier, site_key=key))
            session.commit()
        if targets:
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
            ids = list(session.exec(select(BatchRunModel.id).order_by(BatchRunModel.created_at.desc(), BatchRunModel.id.desc()).limit(limit)).all())
        return [self.get(identifier) for identifier in ids]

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
            for item in session.exec(select(BatchItemModel).where(BatchItemModel.batch_id == job_id).order_by(BatchItemModel.account_id)).all():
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
