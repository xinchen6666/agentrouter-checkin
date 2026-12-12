"""The single account execution entry point (D-01/D-05/D-06/D-08/D-10/D-12)."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, update
from sqlalchemy.orm import defer
from sqlmodel import Session, select

from checkin_app.core.events import AsyncEventBus
from checkin_app.core.scheduler import as_utc, get_account_site, next_run_time, site_today
from checkin_app.core.session_expiry import freeze_cookie_lifetimes, session_expiry
from checkin_app.infra.db import begin_immediate, session_factory as default_session_factory
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers import registry
from checkin_app.providers.session_codec import redact, redact_data, redact_url
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, CredentialBundle, SessionState, SiteSpec

logger = logging.getLogger(__name__)
TRIGGERS = frozenset({"manual", "cron", "bot", "catchup"})


@dataclass
class _Concurrency:
    # D-12: all runner instances on the same event loop share site locks and
    # the process' three execution slots. Separate test loops cannot share locks.
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(3))
    sites: dict[str, asyncio.Lock] = field(default_factory=dict)
    last_finished: dict[str, float] = field(default_factory=dict)


_RUNTIME: weakref.WeakKeyDictionary[Any, _Concurrency] = weakref.WeakKeyDictionary()


def _runtime() -> _Concurrency:
    loop = asyncio.get_running_loop()
    if loop not in _RUNTIME:
        _RUNTIME[loop] = _Concurrency()
    return _RUNTIME[loop]


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, Mapping):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _strings(item)]
    return []


def _safe(value: Any, secrets: list[str]) -> Any:
    """D-07: key-based masking plus exact/escaped credential-value masking."""
    value = redact_data(value)
    if isinstance(value, dict):
        return {str(key): _safe(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe(item, secrets) for item in value]
    if isinstance(value, str):
        return redact(value, secrets)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return "[unavailable]"


def _reward_amount(value: Any) -> float | None:
    """Only finite non-negative numbers can constitute confirmed reward."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = float(value)
    except (OverflowError, ValueError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


class ExecutionPersistenceError(RuntimeError):
    """D-08: stable, credential-free error after a rolled-back result write."""


class ClaimLostError(RuntimeError):
    """A reclaimed task must never overwrite the new owner's result."""


class CheckinRunner:
    """Execute every manual/cron/Bot/catchup through ``execute``.

    D-12: claim the account in the database before awaiting a site lock; a
    conflicting call immediately returns ``already_running``. Web/Bot callers
    should display this as a special informational result, not as an error.
    D-08: a run, its account changes and its pending outbox snapshot commit once.
    Notification delivery is exclusively the notify layer's responsibility.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session] = default_session_factory,
        secret_box: SecretBox | None = None,
        event_bus: AsyncEventBus | None = None,
        *,
        run_checkin_fn: Callable[..., Awaitable[CheckinOutcome]] | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        rng: Any = random,
        site_interval: tuple[float, float] = (15, 60),
        claim_ttl: timedelta = timedelta(minutes=15),
        execution_timeout: float = 180,
    ) -> None:
        if secret_box is None:
            raise ValueError("A SecretBox is required")
        if claim_ttl.total_seconds() <= 0 or execution_timeout <= 0:
            raise ValueError("Execution timeouts must be positive")
        if not 0 <= site_interval[0] <= site_interval[1]:
            raise ValueError("Invalid site interval")
        self.session_factory = session_factory
        self.secret_box = secret_box
        self.event_bus = event_bus or AsyncEventBus()
        self.run_checkin_fn = run_checkin_fn or registry.run_checkin
        self.clock = clock or (lambda: datetime.now(UTC))
        self.sleep = sleep
        self.rng = rng
        self.site_interval = site_interval
        self.claim_ttl = claim_ttl
        self.execution_timeout = execution_timeout

    def _expired(self, account: AccountModel, now: datetime) -> bool:
        if account.running_until is not None:
            return as_utc(account.running_until) <= now
        return account.claimed_at is None or as_utc(account.claimed_at) <= now - self.claim_ttl

    def _recover(self, session: Session, account: AccountModel) -> None:
        spec = get_account_site(session, account).to_spec()
        outcome = CheckinOutcome(CheckinStatus.UNVERIFIED,
                                "上次执行异常中断，可能已提交；请人工核验后解除暂停",
                                extra={"crash_recovery": True, "write_uncertain": True})
        self._persist(account.id, account.claim_token, account.execution_trigger or "catchup", spec,
                      as_utc(account.claimed_at) if account.claimed_at else as_utc(self.clock()),
                      outcome, None, None, credential_version=account.credential_version,
                      provider_started=account.execution_started_at, db_session=session)

    def recover_expired(self) -> None:
        """Recover once even when an account is disabled or already held."""
        now = as_utc(self.clock())
        with self.session_factory() as session:
            begin_immediate(session)
            claimed = select(AccountModel).where(AccountModel.claim_token.is_not(None)).options(
                defer(AccountModel.secret_cipher))
            for account in session.exec(claimed).all():
                if self._expired(account, now) and account.execution_phase != "claimed":
                    self._recover(session, account)
            session.commit()

    def _claim(self, account_id: int, token: str, trigger: str = "manual") -> bool:
        """Serialize identity edits/deletion and lease acquisition in SQLite."""
        now = as_utc(self.clock())
        with self.session_factory() as session:
            begin_immediate(session)
            account = session.get(AccountModel, account_id)
            if account is None:
                raise LookupError("Account not found")
            if account.claim_token:
                if not self._expired(account, now):
                    return False
                if account.execution_phase != "claimed":
                    self._recover(session, account)
                    session.commit()
                    return False
            account.claim_token, account.claimed_at, account.running_until = token, now, now + self.claim_ttl
            account.execution_phase, account.execution_trigger = "claimed", trigger
            account.execution_version = account.credential_version
            account.execution_started_at = None
            session.add(account)
            session.commit()
            return True

    def _submitted(self, account_id: int, token: str, version: int, started: datetime) -> None:
        # Persist BEFORE entering any provider: a hard crash can bypass finally.
        with self.session_factory() as session:
            result = session.exec(update(AccountModel).where(
                AccountModel.id == account_id, AccountModel.claim_token == token,
                AccountModel.credential_version == version).values(
                    execution_phase="submitted", execution_started_at=started,
                    running_until=as_utc(self.clock()) + self.claim_ttl
                ).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise ClaimLostError("Account execution claim was lost")
            session.commit()

    def _renew(self, account_id: int, token: str) -> bool:
        with self.session_factory() as session:
            result = session.exec(
                update(AccountModel).where(AccountModel.id == account_id, AccountModel.claim_token == token)
                .values(running_until=as_utc(self.clock()) + self.claim_ttl)
                .execution_options(synchronize_session=False)
            )
            session.commit()
            return result.rowcount == 1

    def _release(self, account_id: int, token: str, *, uncertain: bool = False) -> None:
        values: dict[str, Any] = {"claim_token": None, "claimed_at": None, "running_until": None,
                                  "execution_phase": None, "execution_trigger": None, "execution_version": None, "execution_started_at": None}
        if uncertain:
            # [DECISION] if a remote action may have happened but D-08 persistence
            # failed, hold the account rather than automatically repeating a write.
            values = {"manual_hold": True, "execution_phase": "submitted", "running_until": as_utc(self.clock())}
        with self.session_factory() as session:
            session.exec(
                update(AccountModel).where(AccountModel.id == account_id, AccountModel.claim_token == token)
                .values(**values).execution_options(synchronize_session=False)
            )
            session.commit()

    async def _heartbeat(self, account_id: int, token: str, stop: asyncio.Event, owner: asyncio.Task[Any]) -> None:
        """D-12: queued site work retains its account lease without holding DB locks."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=min(30, self.claim_ttl.total_seconds() / 3))
            except TimeoutError:
                try:
                    if self._renew(account_id, token):
                        continue
                except Exception:
                    pass
                # [DECISION] loss of a lease interrupts the old provider; token
                # checks in _persist also prevent a stale result from committing.
                owner.cancel()
                return

    async def _publish(self, event: str, payload: dict[str, Any]) -> None:
        try:
            await self.event_bus.publish(event, payload)
        except Exception:
            # D-08: delivery hints can fail without changing a committed result.
            logger.warning("Check-in event delivery failed")

    def _credentials(self, account: AccountModel) -> tuple[dict[str, Any], CredentialBundle, SessionState | None]:
        raw = self.secret_box.decrypt(account.secret_cipher)
        values = {key: value for key, value in raw.items() if key in CredentialBundle.__dataclass_fields__}
        values.setdefault("auth_type", account.auth_type)
        credentials = CredentialBundle(**values)
        saved = raw.get("session")
        state = None
        if isinstance(saved, Mapping) and saved.get("verified") is True:
            state = SessionState(**{key: value for key, value in saved.items() if key in SessionState.__dataclass_fields__})
        elif raw.get("session_verified") is True:
            state = SessionState(
                cookies=dict(credentials.cookies), cookie_attributes=dict(credentials.cookie_attributes),
                api_user=credentials.api_user, verified=True, session_created_at=account.session_created_at,
            )
        return raw, credentials, state

    def _public_outcome(self, outcome: CheckinOutcome, secrets: list[str]) -> CheckinOutcome:
        traces = []
        for trace in outcome.traces:
            values = asdict(trace)
            with suppress(ValueError):
                values["url"] = redact_url(values["url"], secrets)
            traces.append(type(trace)(**_safe(values, secrets)))
        domain = ""
        with suppress(ValueError):
            domain = redact_url(outcome.domain_used, secrets)
        # [DECISION] callers receive the public result only; verified cookies are
        # consumed below and never returned for accidental API serialization.
        return replace(
            outcome, message=redact(outcome.message, secrets), domain_used=domain,
            updated_session=None, traces=traces, extra=_safe(outcome.extra, secrets),
        )

    def _persist(
        self, account_id: int, token: str, trigger: str, spec: SiteSpec,
        started: datetime, outcome: CheckinOutcome, raw: dict[str, Any] | None,
        updated_session: SessionState | None, *, credential_version: int | None = None,
        provider_started: datetime | None = None, db_session: Session | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        finished = as_utc(self.clock())
        with (nullcontext(db_session) if db_session is not None else self.session_factory()) as session:
            # Acquire the write lock using our token before reading account state.
            owned = session.exec(
                update(AccountModel).where(AccountModel.id == account_id, AccountModel.claim_token == token,
                                           AccountModel.credential_version == credential_version if credential_version is not None else True)
                .values(running_until=finished + self.claim_ttl).execution_options(synchronize_session=False)
            )
            if owned.rowcount != 1:
                raise ClaimLostError("Account execution claim was lost")
            account = session.get(AccountModel, account_id)
            previous = account.last_status
            evidence_day = outcome.verification.business_date
            if evidence_day:
                try:
                    evidence_day = datetime.strptime(evidence_day, "%Y-%m-%d").date().isoformat()
                except (ValueError, TypeError):
                    evidence_day = None
            provider_started = as_utc(provider_started or started)
            if not evidence_day and site_today(spec, provider_started) == site_today(spec, finished):
                evidence_day = site_today(spec, provider_started)
                outcome.verification.date_source = "provider_same_day"
            if outcome.status.is_ok and not evidence_day:
                outcome.status, outcome.message = CheckinStatus.UNVERIFIED, "跨日执行缺少站点业务日期，请人工核验"
                outcome.verification.reward_confirmed = None
            outcome.verification.business_date = evidence_day
            today = evidence_day
            account.last_run_at = finished
            account.last_status = outcome.status.value
            account.updated_at = finished
            if outcome.status.is_ok:
                account.last_success_date = max(account.last_success_date or "", today)
                account.consecutive_failures = 0
            elif outcome.status == CheckinStatus.FAILED:
                account.consecutive_failures += 1
                if account.consecutive_failures >= 3:
                    account.manual_hold = True  # D-12 circuit breaker.
            elif outcome.status == CheckinStatus.MANUAL_REQUIRED:
                account.manual_hold = True
            if outcome.extra.get("crash_recovery"):
                account.manual_hold = True
            # UNVERIFIED changes neither success nor failure counters (D-06).
            account.next_run_at = next_run_time(
                account, spec, finished, rng=self.rng,
                tomorrow=outcome.status == CheckinStatus.UNVERIFIED or bool(outcome.extra.get("write_timeout")),
            )
            if raw is not None and updated_session is not None and updated_session.verified is True:
                # D-03/D-10: only a verified rolling session replaces credentials;
                # domain/path/secure attributes survive the encrypted round trip.
                rolling = freeze_cookie_lifetimes(asdict(updated_session), finished)
                saved = dict(raw)
                saved.update(
                    cookies=rolling["cookies"], cookie_attributes=rolling["cookie_attributes"],
                    api_user=updated_session.api_user, session=rolling, session_verified=True,
                )
                account.secret_cipher = self.secret_box.encrypt(saved)
                account.session_expires_at = session_expiry(account.auth_type, saved)
                account.session_created_at = updated_session.session_created_at
                account.api_user = updated_session.api_user
            account.claim_token = account.claimed_at = account.running_until = None
            account.execution_phase = account.execution_trigger = account.execution_version = account.execution_started_at = None
            reward = _reward_amount(outcome.verification.reward_confirmed)
            outcome.verification.reward_confirmed = reward
            confirmed_reward = 0.0
            if outcome.status.is_ok and reward is not None:
                # D-05: success suppresses automatic retries, not later evidence.
                # Under the same writer lock, credit only the daily amount not
                # already committed for this account/site/business date. Prior
                # unknown/zero confirmations consume no credit; corrections can
                # increase the cumulative amount but never undo an earlier credit.
                credited = session.exec(select(RunLogModel.reward).where(
                    RunLogModel.account_id == account_id,
                    RunLogModel.site_key == spec.key,
                    RunLogModel.business_date == today,
                    RunLogModel.status.in_((CheckinStatus.SUCCESS.value, CheckinStatus.ALREADY.value)),
                )).all()
                try:
                    already_counted = math.fsum(
                        amount for value in credited if (amount := _reward_amount(value)) is not None
                    )
                except OverflowError:
                    # Non-negative historical credits can overflow only above
                    # every finite incoming amount: no further credit is due.
                    already_counted = math.inf
                confirmed_reward = max(0.0, reward - already_counted)
            evidence = asdict(outcome.verification)
            evidence["write_timeout"] = bool(outcome.extra.get("write_timeout"))
            evidence["write_uncertain"] = bool(outcome.extra.get("write_uncertain") or outcome.verification.write_uncertain)
            evidence["extra"] = outcome.extra
            run = RunLogModel(
                account_id=account_id, site_key=spec.key, status=outcome.status.value, message=outcome.message,
                trigger=trigger, domain_used=outcome.domain_used,
                balance_before=asdict(outcome.balance_before) if outcome.balance_before else None,
                balance_after=asdict(outcome.balance_after) if outcome.balance_after else None,
                reward=confirmed_reward, balance_delta=outcome.balance_delta, usage=outcome.usage,
                traces=[trace.to_dict() for trace in outcome.traces], evidence=evidence,
                started_at=started, provider_started_at=provider_started, business_date=today, finished_at=finished, created_at=finished,
            )
            session.add(account)
            session.add(run)
            session.flush()  # FK id only; D-08 forbids a commit at this point.
            payload = {
                "schema_version": 1, "run_id": run.id,
                "account_id": account_id, "account_name": account.name,
                "site_key": spec.key, "site_name": spec.name, "timezone": spec.timezone, "date": today, "business_date": today,
                "status": outcome.status.value, "previous_status": previous,
                "status_changed": previous != outcome.status.value,
                "needs_attention": not outcome.status.is_ok,
                "needs_relogin": outcome.status == CheckinStatus.MANUAL_REQUIRED,
                "message": outcome.message, "masked_message": outcome.message, "trigger": trigger,
                "domain_used": outcome.domain_used, "balance_before": run.balance_before, "balance_after": run.balance_after,
                "reward": confirmed_reward, "reward_known": evidence.get("reward_confirmed") is not None,
                "balance_delta": outcome.balance_delta, "usage": outcome.usage,
                "evidence": evidence, "traces": run.traces,
                "started_at": started.isoformat(), "finished_at": finished.isoformat(),
            }
            payload = _safe(payload, _strings(raw) + (_strings(asdict(updated_session)) if updated_session else []))
            session.add(NotificationOutboxModel(run_id=run.id, payload=payload, status="pending", created_at=finished))
            if db_session is None:
                session.commit()  # D-08: exactly one result transaction commit.
            return payload, previous

    async def execute(self, account_id: int, trigger: str = "manual") -> CheckinOutcome | str:
        """Return a public CheckinOutcome or an informational skip reason.

        ``already_running`` must be shown by Web/Bot as an in-progress message.
        [DECISION] pause/manual_hold applies to every trigger; the Web must
        explicitly clear a hold before retrying. Manual/Bot may reverify today's
        successful account, while cron/catchup are idempotent by site-local date.
        """
        if trigger not in TRIGGERS:
            raise ValueError("Invalid check-in trigger")
        token = uuid.uuid4().hex
        if not self._claim(account_id, token, trigger):
            with self.session_factory() as session:
                held = session.get(AccountModel, account_id)
                return "manual_hold" if held and held.manual_hold else "already_running"
        stop = asyncio.Event()
        owner = asyncio.current_task()
        heartbeat = asyncio.create_task(self._heartbeat(account_id, token, stop, owner))
        attempted = False
        persisted = False
        started = as_utc(self.clock())
        spec: SiteSpec | None = None
        raw: dict[str, Any] | None = None
        secrets: list[str] = []
        credential_version: int | None = None
        provider_started: datetime | None = None
        try:
            with self.session_factory() as session:
                account = session.get(AccountModel, account_id)
                site = get_account_site(session, account)
                spec = site.to_spec(self.secret_box)
                if not account.enabled or not site.enabled:
                    return "paused"
                if account.manual_hold:
                    return "manual_hold"
                if trigger in {"cron", "catchup"} and account.last_success_date == site_today(spec, started):
                    return "already_checked_in"
                account_name = account.name
                credential_version = account.credential_version
                try:
                    raw, credentials, saved_session = self._credentials(account)
                    secrets = _strings(raw)
                    preparation_error = False
                except Exception:
                    # D-07: invalid ciphertext/schema must never expose its value.
                    credentials = saved_session = None
                    preparation_error = True
                proxy = credentials.proxy_override if credentials is not None else None
                if proxy is None:
                    proxy = account.proxy_override
                if proxy:
                    from urllib.parse import unquote, urlsplit
                    parsed_proxy = urlsplit(proxy)
                    secrets.extend([proxy, unquote(parsed_proxy.username or ""), unquote(parsed_proxy.password or "")])
                if spec.proxy_url:
                    from urllib.parse import unquote, urlsplit
                    parsed_proxy = urlsplit(spec.proxy_url)
                    secrets.extend([spec.proxy_url, unquote(parsed_proxy.username or ""), unquote(parsed_proxy.password or "")])
            state = _runtime()
            lock = state.sites.setdefault(spec.key, asyncio.Lock())
            async with lock:
                previous_finished = state.last_finished.get(spec.key)
                if previous_finished is not None and self.site_interval[1] > 0:
                    # D-12: delay after the previous provider finished, not after
                    # its start; waiting sites do not consume a global slot.
                    gap = self.rng.uniform(*self.site_interval)
                    remaining = gap - (asyncio.get_running_loop().time() - previous_finished)
                    if remaining > 0:
                        await self.sleep(remaining)
                async with state.semaphore:
                    if not self._renew(account_id, token):
                        raise ClaimLostError("Account execution claim was lost")
                    with self.session_factory() as session:
                        current = session.get(AccountModel, account_id)
                        current_site = get_account_site(session, current)
                        # A Web pause while waiting behind another site account
                        # must take effect before this task makes network calls.
                        if not current.enabled or not current_site.enabled:
                            return "paused"
                        if current.manual_hold:
                            return "manual_hold"
                        if current.credential_version != credential_version:
                            raise ClaimLostError("Account credentials changed")
                        if trigger in {"cron", "catchup"} and current.last_success_date == site_today(spec, self.clock()):
                            return "already_checked_in"
                    await self._publish("checkin_started", _safe({
                        "account_id": account_id, "account_name": account_name, "site_key": spec.key,
                        "trigger": trigger, "started_at": started.isoformat(),
                    }, secrets))
                    if preparation_error:
                        outcome = CheckinOutcome(CheckinStatus.MANUAL_REQUIRED, "凭据不可读取，请在网页更新凭据")
                    else:
                        provider_started = as_utc(self.clock())
                        self._submitted(account_id, token, credential_version, provider_started)
                        attempted = True
                        try:
                            outcome = await asyncio.wait_for(
                                self.run_checkin_fn(spec, credentials, session=saved_session, proxy=proxy),
                                timeout=self.execution_timeout,
                            )
                        except TimeoutError:
                            # D-06: an outer deadline cannot prove no write happened.
                            outcome = CheckinOutcome(CheckinStatus.UNVERIFIED, "执行超时，请核验站点签到结果", extra={"write_timeout": True})
                        except Exception:
                            # [DECISION] unknown provider exceptions may follow a
                            # write; suppress same-day retries conservatively.
                            outcome = CheckinOutcome(CheckinStatus.UNVERIFIED, "执行异常，签到结果需要人工核验")
                        finally:
                            state.last_finished[spec.key] = asyncio.get_running_loop().time()
                    updated_session = outcome.updated_session
                    if updated_session is not None:
                        secrets.extend(_strings(asdict(updated_session)))
                    public = self._public_outcome(outcome, secrets)
                    try:
                        payload, previous = self._persist(account_id, token, trigger, spec, started, public, raw, updated_session, credential_version=credential_version, provider_started=provider_started)
                        persisted = True
                        public.extra = {**public.extra, "run_id": payload["run_id"]}
                    except ClaimLostError:
                        raise
                    except Exception:
                        raise ExecutionPersistenceError("Unable to persist check-in result") from None
            await self._publish("checkin_finished", payload)
            if previous != public.status.value:
                await self._publish("account_status_changed", payload)
            return public
        except asyncio.CancelledError:
            if attempted and not persisted and spec is not None:
                # D-06: cancellation during a remote write is also uncertain.
                cancelled = CheckinOutcome(CheckinStatus.UNVERIFIED, "执行中断，请核验站点签到结果", extra={"write_timeout": True})
                with suppress(Exception):
                    self._persist(account_id, token, trigger, spec, started, cancelled, None, None, credential_version=credential_version, provider_started=provider_started)
                    persisted = True
            raise
        finally:
            stop.set()
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            if not persisted:
                try:
                    self._release(account_id, token, uncertain=attempted)
                except Exception:
                    logger.warning("Account claim cleanup failed for account %s", account_id)
