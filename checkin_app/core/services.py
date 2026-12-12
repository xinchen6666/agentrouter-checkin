"""Shared Web/Bot business facades (D-01/D-03/D-05/D-07/D-08/D-12).

Database methods are synchronous and use short session_factory contexts. Only
execution methods await the injected runner; no facade calls a provider itself.
"""

from __future__ import annotations

import ipaddress
import math
import random
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import delete
from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from checkin_app.core.account_labels import label_change, normalize_group, normalize_tags
from checkin_app.core.errors import SafeUserError
from checkin_app.core.queries import cached_stats, latest_public_runs, public_accounts
from checkin_app.core.scheduler import as_utc, get_account_site, next_run_time, site_today, validate_cron
from checkin_app.core.selection import parse_selection, selected_accounts, selection_token
from checkin_app.core.session_expiry import freeze_cookie_lifetimes, session_expiry
from checkin_app.infra.db import begin_immediate, session_factory as default_session_factory
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.session_codec import redact_url, validate_cookie_scopes
from checkin_app.providers.types import BUILTIN_SITES, CheckinOutcome, CheckinStatus, CredentialBundle, SiteSpec

_ACCOUNT_FIELDS = frozenset({"site_id", "site_key", "name", "auth_type", "enabled", "cron_expr", "jitter_seconds", "proxy_override", "note", "group_name", "tags"})
_AUTH_TYPES = frozenset({"password", "session", "access_token", "oauth_github"})


def validate_proxy_url(value: str | None) -> str | None:
    """Validate an HTTP/SOCKS proxy without ever echoing its userinfo (D-07)."""
    if value is None or value == "":
        return None
    try:
        if not isinstance(value, str) or any(char.isspace() or unicodedata.category(char) == "Cc" for char in value):
            raise ValueError
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
        if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not host:
            raise ValueError
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            dns = host.rstrip(".").encode("idna").decode("ascii")
            if not dns or len(dns) > 253 or any(
                not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in dns.split(".")
            ):
                raise ValueError
        return value
    except (ValueError, UnicodeError):
        raise SafeUserError("invalid_proxy", "Invalid proxy URL") from None


def _run_summary(run: RunLogModel | None, timezone: str = "Asia/Shanghai") -> dict[str, Any] | None:
    if run is None:
        return None
    # An explicit zero is known; the DB's default zero without evidence is not.
    # Older positive persisted rewards predate the evidence field and remain valid.
    evidence = run.evidence if isinstance(run.evidence, Mapping) else {}
    confirmed = evidence.get("reward_confirmed")
    try:
        confirmed_valid = type(confirmed) in (int, float) and math.isfinite(confirmed) and confirmed >= 0
        legacy_positive = ("reward_confirmed" not in evidence and type(run.reward) in (int, float)
                           and math.isfinite(run.reward) and run.reward > 0)
    except (OverflowError, TypeError, ValueError):
        confirmed_valid = legacy_positive = False
    reward_known = (run.reward_known if isinstance(getattr(run, "reward_known", None), bool)
                    else run.status in {"success", "already"} and (confirmed_valid or legacy_positive))
    # D-07: runner-persisted public data only; never load account.secret_cipher.
    return {
        "id": run.id, "account_id": run.account_id, "site_key": run.site_key, "timezone": timezone,
        "status": run.status, "message": run.message, "trigger": run.trigger,
        "business_date": run.business_date, "provider_started_at": run.provider_started_at,
        "domain_used": run.domain_used, "balance_before": run.balance_before, "balance_after": run.balance_after,
        "reward": run.reward, "reward_known": reward_known, "balance_delta": run.balance_delta, "usage": run.usage,
        "evidence": run.evidence, "traces": run.traces,
        "started_at": as_utc(run.started_at), "finished_at": as_utc(run.finished_at) if run.finished_at else None,
    }


def _account_view(account: AccountModel, site: SiteModel, latest: RunLogModel | None = None, *,
                  now: datetime) -> dict[str, Any]:
    from checkin_app.core.issues import expiry_state
    result = {
        "id": account.id, "site_id": site.id, "site_key": site.key, "site_name": site.name, "site_kind": site.kind,
        "name": account.name, "auth_type": account.auth_type, "enabled": account.enabled,
        "cron_expr": account.cron_expr, "jitter_seconds": account.jitter_seconds, "timezone": site.timezone,
        "next_run_at": as_utc(account.next_run_at) if account.next_run_at else None,
        "last_run_at": as_utc(account.last_run_at) if account.last_run_at else None,
        "last_success_date": account.last_success_date, "last_status": account.last_status,
        "manual_hold": account.manual_hold, "consecutive_failures": account.consecutive_failures,
        "note": account.note, "group_name": account.group_name, "tags": list(account.tags),
        "has_credentials": bool(account.secret_cipher),
        "session_created_at": account.session_created_at,
        "session_expires_at": as_utc(account.session_expires_at) if account.session_expires_at else None,
        "session_expiry": expiry_state(account.auth_type, account.session_expires_at, now),
        "latest_run": _run_summary(latest, site.timezone),
        "selection_token": selection_token(account, site),
    }
    # D-07: a proxy URL may contain a password; the public facade masks userinfo.
    result["proxy_override"] = redact_url(account.proxy_override) if account.proxy_override else None
    return result


def _site_view(site: SiteModel) -> dict[str, Any]:
    values = asdict(site.to_spec())
    values.update(id=site.id, enabled=site.enabled, is_builtin=site.key in BUILTIN_SITES,
                  recommended_auth_type="password" if site.kind == "agentrouter" else "session",
                  auth_hint="邮箱密码重登才触发签到；Cookie/Token 仅作只读核验。" if site.kind == "agentrouter" else "推荐导入本站 Session；密码与访问令牌需站点支持。")
    values["proxy_url"] = redact_url(site.proxy_url) if site.proxy_url else None
    return values


def _assert_idle_claim(account: AccountModel, now: datetime) -> None:
    """Fence live or uncertain owners inside an identity/config write lock."""
    if not account.claim_token:
        return
    if account.running_until is None or as_utc(account.running_until) > as_utc(now):
        raise SafeUserError("account_busy", "Account is currently running")
    if account.execution_phase == "submitted":
        raise SafeUserError("execution_recovery_required", "Interrupted execution requires recovery before identity changes")
    # Invalidate an expired, never-submitted owner in the same transaction. Its
    # heartbeat/submission/persistence token checks cannot write through this.
    account.claim_token = account.claimed_at = account.running_until = None
    account.execution_phase = None


class AccountService:
    """D-07: encrypted credential writes and public account projections only."""

    def __init__(
        self,
        session_factory: Callable[[], Session] = default_session_factory,
        secret_box: SecretBox | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        rng: Any = random,
    ) -> None:
        if secret_box is None:
            raise ValueError("A SecretBox is required")
        self.session_factory = session_factory
        self.secret_box = secret_box
        self.clock = clock or (lambda: datetime.now(UTC))
        self.rng = rng

    def _get(self, session: Session, account_id: int) -> AccountModel:
        account = session.get(AccountModel, account_id)
        if account is None:
            raise LookupError("Account not found")
        return account

    def _assert_idle(self, account: AccountModel, session: Session) -> None:
        # This check runs under the same BEGIN IMMEDIATE as delete/rebinding.
        # SQLite may reuse a deleted integer ID. An accepted queued target must
        # never silently execute a newly created identity or replacement bundle.
        from checkin_app.infra.batches import BatchItemModel, BatchRunModel
        active_item = session.exec(select(BatchItemModel.id).join(BatchRunModel).where(
            BatchItemModel.account_id == account.id,
            BatchItemModel.status.in_(("queued", "running")),
            BatchRunModel.status.in_(("queued", "running")),
        ).limit(1)).first()
        if active_item is not None:
            raise SafeUserError("account_batch_active", "Account belongs to an active batch")
        # Replacing a running identity is refused; expired claims are invalidated
        # here so a stale provider cannot roll a session into a replacement bundle.
        _assert_idle_claim(account, self.clock())

    def _credentials(self, value: Any, auth_type: str) -> dict[str, Any]:
        if is_dataclass(value):
            value = asdict(value)
        if not isinstance(value, Mapping):
            raise ValueError("Credentials must be an object")
        allowed = set(CredentialBundle.__dataclass_fields__) | {"session", "session_verified"}
        if set(value) - allowed:
            raise ValueError("Unknown credential fields")
        payload = dict(value)
        payload.setdefault("auth_type", auth_type)
        if payload["auth_type"] not in _AUTH_TYPES:
            raise ValueError("Invalid authentication type")
        for key in ("username", "password", "access_token", "github_session", "api_user", "proxy_override"):
            if key in payload and payload[key] is not None and not isinstance(payload[key], str):
                raise ValueError("Invalid credential field type")
        cookies = payload.get("cookies", {})
        if not isinstance(cookies, dict) or any(not isinstance(key, str) or not isinstance(item, str) for key, item in cookies.items()):
            raise ValueError("Cookies must contain string names and values")
        attrs = payload.get("cookie_attributes", {})
        if not isinstance(attrs, dict) or any(not isinstance(item, dict) for item in attrs.values()):
            raise ValueError("Invalid cookie attributes")
        # D-03/D-10: a Web import is unverified input. Only the runner can mark a
        # saved session verified after the provider authenticates it.
        payload.pop("session", None)
        payload.pop("session_verified", None)
        if "proxy_override" in payload:
            payload["proxy_override"] = validate_proxy_url(payload["proxy_override"])
        return payload

    @staticmethod
    def _check_cookie_scopes(payload: dict, site: SiteModel) -> None:
        try:
            validate_cookie_scopes(payload.get("cookies", {}), payload.get("cookie_attributes", {}), site.to_spec().trusted_origins)
        except (ValueError, TypeError):
            raise SafeUserError("invalid_cookie_scope", "Invalid cookie scope") from None

    @staticmethod
    def _validate(values: dict[str, Any]) -> None:
        if set(values) - _ACCOUNT_FIELDS:
            raise ValueError("Unknown account fields")
        if "name" in values:
            if not isinstance(values["name"], str) or not values["name"].strip():
                raise ValueError("Account name is required")
            values["name"] = values["name"].strip()
        if "group_name" in values:
            values["group_name"] = normalize_group(values["group_name"])
        if "tags" in values:
            values["tags"] = normalize_tags(values["tags"])
        if "cron_expr" in values:
            validate_cron(values["cron_expr"])
        if "jitter_seconds" in values and (not isinstance(values["jitter_seconds"], int) or values["jitter_seconds"] < 0):
            raise ValueError("Jitter must be a nonnegative integer")
        if "enabled" in values and not isinstance(values["enabled"], bool):
            raise ValueError("Enabled must be a boolean")
        if "auth_type" in values and values["auth_type"] not in _AUTH_TYPES:
            raise ValueError("Invalid authentication type")
        if "proxy_override" in values:
            values["proxy_override"] = validate_proxy_url(values["proxy_override"])

    def _public_views(self, session: Session, account_id: int | None = None, site_key: str | None = None,
                      *, attention_limit: int | None = None, today: str | None = None) -> list[dict[str, Any]]:
        now = as_utc(self.clock())
        accounts = public_accounts(session, account_id, attention_limit=attention_limit,
                                   today_filter=(today, now) if today else None)
        sites = session.exec(select(SiteModel)).all()
        by_id, by_key = {site.id: site for site in sites}, {site.key: site for site in sites}
        targets = []
        for account in accounts:
            site = by_id.get(account.site_id) or by_key.get(account.site_key)
            if site is None:
                raise LookupError("Account site not found")
            if site_key is None or site.key == site_key:
                targets.append((account, site))
        latest = latest_public_runs(session, [account.id for account, _ in targets])
        result = []
        for account, site in targets:
            run = latest.get(account.id)
            view = _account_view(account, site, run, now=now)
            if run is not None and run.site_key != site.key:
                historical_site = by_key.get(run.site_key)
                view["latest_run"]["timezone"] = historical_site.timezone if historical_site else "UTC"
            result.append(view)
        return result

    def list_accounts(self, site_key: str | None = None, *, today: str | None = None) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            return self._public_views(session, site_key=site_key, today=today)

    def list_attention_accounts(self, limit: int = 8) -> list[dict[str, Any]]:
        """Bounded operational shortcuts; latest_run is a public summary only."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid account attention limit")
        with self.session_factory() as session:
            return self._public_views(session, attention_limit=limit)

    def issue_summary(self) -> dict[str, Any]:
        from checkin_app.core.issues import issue_summary
        with self.session_factory() as session:
            return issue_summary(session, as_utc(self.clock()))

    def list_issues(self, *, kind: str = "", site_key: str = "", page: int = 1) -> dict[str, Any]:
        from checkin_app.core.issues import list_issues
        with self.session_factory() as session:
            return list_issues(session, as_utc(self.clock()), kind=kind, site_key=site_key, page=page)

    def get_account(self, account_id: int) -> dict[str, Any]:
        """Return metadata/latest summary; use history for full evidence/traces."""
        with self.session_factory() as session:
            views = self._public_views(session, account_id=account_id)
            if not views:
                raise LookupError("Account not found")
            return views[0]

    def create_account(self, data: Mapping[str, Any] | None = None, *, credentials: Any = None, **fields: Any) -> dict[str, Any]:
        values = {**dict(data or {}), **fields}
        if credentials is None:
            credentials = values.pop("credentials", None)
        self._validate(values)
        if not values.get("name"):
            raise ValueError("Account name is required")
        auth_type = values.get("auth_type", getattr(credentials, "auth_type", "session"))
        payload = self._credentials(credentials, auth_type)
        values["auth_type"] = payload["auth_type"]
        proxy = values.get("proxy_override", payload.get("proxy_override"))
        if proxy is not None:
            payload["proxy_override"] = validate_proxy_url(proxy)
        values["proxy_override"] = redact_url(proxy) if proxy else None
        now = as_utc(self.clock())
        try:
            payload = freeze_cookie_lifetimes(payload, now)
            cipher = self.secret_box.encrypt(payload)
        except Exception:
            raise SafeUserError("credentials_encryption_failed", "Unable to encrypt credentials") from None
        with self.session_factory() as session:
            account = AccountModel(**values, secret_cipher=cipher, created_at=now, updated_at=now,
                                   session_expires_at=session_expiry(payload["auth_type"], payload))
            site = get_account_site(session, account)
            self._check_cookie_scopes(payload, site)
            account.site_id, account.site_key = site.id, site.key
            account.next_run_at = next_run_time(account, site.to_spec(), now, rng=self.rng)
            session.add(account)
            session.commit()
            session.refresh(account)
            return _account_view(account, site, now=now)

    def update_account(self, account_id: int, data: Mapping[str, Any] | None = None, *,
                       expected_selection: str | None = None, **fields: Any) -> dict[str, Any]:
        values = {**dict(data or {}), **fields}
        credential_value = values.pop("credentials", None)
        self._validate(values)
        with self.session_factory() as session:
            begin_immediate(session)
            account = self._get(session, account_id)
            sensitive = credential_value is not None or bool({"site_id", "site_key", "auth_type", "proxy_override"} & values.keys())
            if sensitive:
                self._assert_idle(account, session)
            old_site = get_account_site(session, account)
            if expected_selection is not None and selection_token(account, old_site) != expected_selection:
                raise SafeUserError("selection_changed")
            old_raw = None
            if (credential_value is not None and "proxy_override" not in values) or (credential_value is None and "proxy_override" in values):
                try:
                    old_raw = self.secret_box.decrypt(account.secret_cipher)
                except Exception:
                    raise SafeUserError("credentials_unreadable", "Unable to read existing credentials") from None
            proxy_supplied = "proxy_override" in values
            new_proxy = values.pop("proxy_override", None)
            if "auth_type" in values and values["auth_type"] != account.auth_type and credential_value is None:
                # [DECISION] changing authentication mode requires its new bundle.
                raise SafeUserError("credentials_required", "New authentication credentials are required")
            # A metadata-only edit from the Web still posts the visible schedule.
            # Never re-roll jitter or move an already due run for an unchanged plan.
            schedule_changed = any(key in values and values[key] != getattr(account, key)
                                   for key in ("cron_expr", "jitter_seconds"))
            if "site_key" in values and "site_id" not in values:
                account.site_id = None
            for key, value in values.items():
                setattr(account, key, value)
            site = get_account_site(session, account)
            account.site_id, account.site_key = site.id, site.key
            if site.key != old_site.key:
                # [DECISION] changing sites must bind fresh credentials, not send
                # the old site's secret to a new trusted-origin configuration.
                if credential_value is None:
                    raise SafeUserError("credentials_required", "New site credentials are required")
                account.last_success_date = None
                account.last_status = None
                account.last_run_at = None
            payload = None
            if credential_value is not None:
                payload = self._credentials(credential_value, account.auth_type)
                self._check_cookie_scopes(payload, site)
                payload = freeze_cookie_lifetimes(payload, as_utc(self.clock()))
                account.session_expires_at = session_expiry(payload["auth_type"], payload)
                # Connection settings survive unrelated credential replacement.
                if not proxy_supplied:
                    payload["proxy_override"] = (old_raw or {}).get("proxy_override", account.proxy_override)
                account.auth_type = payload["auth_type"]
                account.session_created_at = None
                account.api_user = payload.get("api_user")
            if proxy_supplied:
                # Reuse the already decoded/new payload, encrypt only once.
                payload = payload if payload is not None else dict(old_raw or {})
                payload["proxy_override"] = new_proxy
                account.proxy_override = redact_url(new_proxy) if new_proxy else None
            if payload is not None:
                try:
                    account.secret_cipher = self.secret_box.encrypt(payload)
                except Exception:
                    raise SafeUserError("credentials_encryption_failed", "Unable to encrypt credentials") from None
            if sensitive:
                account.credential_version += 1
            if schedule_changed or site.id != old_site.id:
                account.next_run_at = next_run_time(account, site.to_spec(), self.clock(), rng=self.rng)
            account.updated_at = as_utc(self.clock())
            return self._save_account(session, account)

    def _save_account(self, session: Session, account: AccountModel) -> dict[str, Any]:
        # Render the same bounded latest-run projection as GET, under this
        # write transaction so a concurrent edit cannot change the response.
        account.selection_revision = uuid4().hex
        session.add(account)
        session.flush()
        view = self._public_views(session, account.id)[0]
        session.commit()
        return view

    def set_credentials(self, account_id: int, credentials: Any) -> dict[str, Any]:
        """D-07: Web form replacement; explicit clear_manual_hold is separate."""
        return self.update_account(account_id, credentials=credentials)

    def clear_manual_hold(self, account_id: int) -> dict[str, Any]:
        with self.session_factory() as session:
            begin_immediate(session)
            account = self._get(session, account_id)
            self._assert_idle(account, session)
            account.manual_hold = False
            account.consecutive_failures = 0
            site = get_account_site(session, account)
            account.next_run_at = next_run_time(account, site.to_spec(), self.clock(), rng=self.rng)
            account.updated_at = as_utc(self.clock())
            return self._save_account(session, account)

    def pause(self, account_id: int) -> dict[str, Any]:
        return self.update_account(account_id, enabled=False)

    def resume(self, account_id: int) -> dict[str, Any]:
        # [DECISION] resuming scheduling does not implicitly bypass manual_hold.
        return self.update_account(account_id, enabled=True)

    def set_selected_enabled(self, selection: list[str], *, enabled: bool) -> int:
        """Match pause/resume semantics; never clear a hold or reschedule here."""
        if type(enabled) is not bool:
            raise ValueError("Invalid enabled flag")
        selected = parse_selection(selection)
        with self.session_factory() as session:
            begin_immediate(session)
            rows = selected_accounts(session, selected)
            now = as_utc(self.clock())
            changed = 0
            for account, _ in rows:
                if account.enabled != enabled:
                    account.enabled, account.updated_at = enabled, now
                    account.selection_revision = uuid4().hex
                    changed += 1
            session.commit()
            return changed

    def organize_selected(self, selection: list[str], *, action: str, value: str = "") -> int:
        """Only rewrite labels and version metadata, never scheduling or credentials."""
        selected = parse_selection(selection)
        change = label_change(action, value)
        with self.session_factory() as session:
            begin_immediate(session)
            rows = selected_accounts(session, selected, labels=True)
            now = as_utc(self.clock())
            changed = 0
            for account, _ in rows:
                group, tags = change(account)
                if (group, tags) != (account.group_name, account.tags):
                    account.group_name, account.tags = group, tags
                    account.selection_revision, account.updated_at = uuid4().hex, now
                    changed += 1
            session.commit()
            return changed

    def delete_account(self, account_id: int) -> None:
        with self.session_factory() as session:
            begin_immediate(session)
            account = self._get(session, account_id)
            self._assert_idle(account, session)
            run_ids = select(RunLogModel.id).where(RunLogModel.account_id == account_id)
            session.exec(delete(NotificationOutboxModel).where(NotificationOutboxModel.run_id.in_(run_ids)))
            session.exec(delete(RunLogModel).where(RunLogModel.account_id == account_id))
            session.delete(account)
            session.commit()


class CheckinService:
    """Shared manual/Bot entry points and public history (D-05/D-07/D-08)."""

    def __init__(self, session_factory: Callable[[], Session] = default_session_factory, runner: Any = None, *, clock: Callable[[], datetime] | None = None) -> None:
        if runner is None:
            raise ValueError("A check-in runner is required")
        self.session_factory = session_factory
        self.runner = runner
        self.clock = clock or (lambda: datetime.now(UTC))
        from checkin_app.core.batches import BatchManager
        self._batches = BatchManager(session_factory, runner, clock=self.clock)

    async def trigger_checkin(self, account_id: int, trigger: str = "manual") -> CheckinOutcome | str:
        return await self.runner.execute(account_id, trigger)

    async def submit_batch(self, site_key: str | None = None, trigger: str = "manual",
                           account_id: int | None = None, request_id: str | None = None, *,
                           selection: list[str] | None = None) -> dict[str, Any]:
        """Persist acceptance, then execute on owned tasks independent of callers."""
        return await self._batches.submit(site_key, trigger, account_id, request_id, selection=selection)

    def get_batch(self, job_id: str) -> dict[str, Any]:
        return self._batches.get(job_id)

    def list_batches(self, limit: int = 10) -> list[dict[str, Any]]:
        return self._batches.list_recent(limit)

    def list_batch_history(self, *, page: int = 1, status: str = "", trigger: str = "") -> dict[str, Any]:
        return self._batches.history(page=page, status=status, trigger=trigger)

    def get_batch_detail(self, job_id: str, *, page: int = 1) -> dict[str, Any]:
        return self._batches.detail(job_id, page=page)

    async def wait_batch(self, job_id: str) -> dict[str, Any]:
        return await self._batches.wait(job_id)

    def recover_batches(self) -> None:
        self._batches.recover_interrupted()

    async def stop(self) -> None:
        await self._batches.stop()

    async def trigger_all(self, site_key: str | None = None, trigger: str = "manual") -> list[dict[str, Any]]:
        """Compatibility wait API. Web/Bot use submit_batch instead of blocking.

        Site workers execute concurrently; the runner remains the sole owner of
        the global three-slot cap, per-site serial lock and random interval.
        """
        job = await self.submit_batch(site_key=site_key, trigger=trigger)
        return (await self.wait_batch(job["id"]))["results"]

    @staticmethod
    def _history_query(account_id: int, limit: int, offset: int, status: str | None):
        if (type(limit) is not int or not 1 <= limit <= 1000 or type(offset) is not int
                or not 0 <= offset <= 1_000_000 or status not in {None, "", *(state.value for state in CheckinStatus)}):
            raise SafeUserError("invalid_history_query", "Invalid history query")
        query = select(RunLogModel).where(RunLogModel.account_id == account_id)
        if status:
            query = query.where(RunLogModel.status == status)
        return query.order_by(RunLogModel.started_at.desc(), RunLogModel.id.desc()).limit(limit).offset(offset)

    def get_run_history(self, account_id: int, limit: int = 50, *, offset: int = 0, status: str | None = None) -> list[dict[str, Any]]:
        query = self._history_query(account_id, limit, offset, status)
        with self.session_factory() as session:
            if session.exec(select(AccountModel.id).where(AccountModel.id == account_id)).first() is None:
                raise LookupError("Account not found")
            timezones = dict(session.execute(select(SiteModel.key, SiteModel.timezone)).all())
            runs = session.exec(query).all()
            return [_run_summary(run, timezones.get(run.site_key, "UTC")) for run in runs]

    def get_run_history_page(self, account_id: int, limit: int = 50, *, offset: int = 0, status: str | None = None) -> dict[str, Any]:
        # Fetch one bounded extra row instead of counting/loading all history.
        if type(limit) is not int or not 1 <= limit <= 100:
            raise SafeUserError("invalid_history_query", "Invalid history page size")
        runs = self.get_run_history(account_id, limit + 1, offset=offset, status=status)
        return {"runs": runs[:limit], "limit": limit, "offset": offset, "status": status or "",
                "has_next": len(runs) > limit, "has_previous": offset > 0}

    def get_monthly_report(self, *, month: str = "", site_key: str = "", dimension: str = "account",
                           order: str = "reward", page: int = 1) -> dict[str, Any]:
        from checkin_app.core.reports import monthly_report
        with self.session_factory() as session:
            return monthly_report(session, as_utc(self.clock()), month=month, site_key=site_key,
                                  dimension=dimension, order=order, page=page)

    def export_report_csv(self, *, start: str, end: str, site_key: str = "") -> bytes:
        from checkin_app.core.report_csv import encode_report
        from checkin_app.core.reports import export_rows
        with self.session_factory() as session:
            rows = export_rows(session, as_utc(self.clock()), start=start, end=end, site_key=site_key)
        # Release the WAL snapshot before encoding or handing data to the client.
        return encode_report(rows)

    def get_stats(self) -> dict[str, Any]:
        """SQL aggregates preserve latest state, attempts and confirmed increments."""
        with self.session_factory() as session:
            return cached_stats(session, as_utc(self.clock()))


def _https_origin(value: str) -> str:
    """D-03: custom credential destinations must be valid HTTPS DNS origins."""
    if not isinstance(value, str):
        raise ValueError("Site URL must be an HTTPS domain")
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").encode("idna").decode("ascii")
        port = parsed.port
        if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError
        if not host or "." not in host or len(host) > 253:
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError
        if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in host.split(".")):
            raise ValueError
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        return f"https://{host.lower()}" + (f":{port}" if port not in {None, 443} else "")
    except (ValueError, UnicodeError):
        raise SafeUserError("invalid_site_url", "Site URL must be an HTTPS domain without credentials, query or path") from None


class SiteService:
    """D-03/D-04/D-09: explicit validated custom origins; seeds stay authoritative."""

    def __init__(self, session_factory: Callable[[], Session] = default_session_factory, secret_box: SecretBox | None = None, *, clock: Callable[[], datetime] | None = None) -> None:
        self.session_factory = session_factory
        self.secret_box = secret_box
        self.clock = clock or (lambda: datetime.now(UTC))

    def _assert_idle(self, session: Session, site: SiteModel) -> None:
        """Site credentials' destination/protocol must not change mid-batch/run."""
        from checkin_app.infra.batches import BatchItemModel, BatchRunModel
        active_item = session.exec(select(BatchItemModel.id).join(BatchRunModel).where(
            BatchItemModel.site_key == site.key,
            BatchItemModel.status.in_(("queued", "running")),
            BatchRunModel.status.in_(("queued", "running")),
        ).limit(1)).first()
        if active_item is not None:
            raise SafeUserError("site_batch_active", "Site belongs to an active batch")
        now = self.clock()
        for account in session.exec(select(AccountModel).where(
            (AccountModel.site_id == site.id) | ((AccountModel.site_id == None) & (AccountModel.site_key == site.key)),  # noqa: E711
            AccountModel.claim_token != None,  # noqa: E711
        )).all():
            _assert_idle_claim(account, now)

    def list_sites(self) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            return [_site_view(site) for site in session.exec(select(SiteModel).order_by(SiteModel.key)).all()]

    def get_site(self, key: str) -> dict[str, Any]:
        with self.session_factory() as session:
            site = session.exec(select(SiteModel).where(SiteModel.key == key)).first()
            if site is None:
                raise LookupError("Site not found")
            return _site_view(site)

    def delete_custom_site(self, key: str) -> None:
        with self.session_factory() as session:
            begin_immediate(session)
            site = session.exec(select(SiteModel).where(SiteModel.key == key)).first()
            if site is None:
                raise LookupError("Site not found")
            if key in BUILTIN_SITES:
                raise SafeUserError("builtin_site_protected", "Builtin sites cannot be deleted")
            self._assert_idle(session, site)
            account = session.exec(select(AccountModel.id).where(
                (AccountModel.site_id == site.id) | (AccountModel.site_key == site.key)).limit(1)).first()
            if account is not None:
                raise SafeUserError("site_has_accounts", "Site still has accounts")
            # Historical timezone/evidence must not drift after key reuse.
            if session.exec(select(RunLogModel.id).where(RunLogModel.site_key == key).limit(1)).first() is not None:
                raise SafeUserError("site_has_history", "Site still has run history")
            session.delete(site)
            session.commit()

    def upsert_custom_site(self, site: SiteSpec | Mapping[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        values = {**(asdict(site) if isinstance(site, SiteSpec) else dict(site or {})), **fields}
        key = values.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", key):
            raise ValueError("Invalid site key")
        if key in BUILTIN_SITES:
            # [DECISION] builtin protocol configuration is owned by infra seeds.
            raise SafeUserError("builtin_site_protected", "Builtin sites cannot be replaced by a custom site")
        if set(values) - (set(SiteSpec.__dataclass_fields__) | {"enabled"}):
            raise ValueError("Unknown site fields")
        with self.session_factory() as session:
            begin_immediate(session)
            current = session.exec(select(SiteModel).where(SiteModel.key == key)).first()
            if current and current.proxy_cipher is not None and self.secret_box is None:
                raise ValueError("SecretBox is required to preserve proxy configuration")
            current_spec = current.to_spec(self.secret_box) if current else None
            merged = {**(asdict(current_spec) if current_spec else {}), **values}
            enabled = merged.pop("enabled", current.enabled if current else True)
            if not isinstance(enabled, bool):
                raise ValueError("Enabled must be a boolean")
            if not all(merged.get(field) for field in ("name", "kind", "base_url")) or merged["kind"] not in {"newapi", "anyrouter", "agentrouter"}:
                raise ValueError("Site name, kind and base URL are required")
            merged["base_url"] = _https_origin(merged["base_url"])
            backups = merged.get("backup_urls", ())
            if not isinstance(backups, (tuple, list)):
                raise ValueError("Backup URLs must be a list")
            merged["backup_urls"] = tuple(_https_origin(url) for url in backups)
            if values.get("proxy_url") == "" and current is not None:
                merged["proxy_url"] = current.to_spec(self.secret_box).proxy_url
            merged["proxy_url"] = validate_proxy_url(merged.get("proxy_url"))
            if merged.get("logout_method", "GET") not in {"GET", "POST"}:
                raise ValueError("Invalid logout method")
            if "waf_cookie_names" in merged:
                merged["waf_cookie_names"] = tuple(merged["waf_cookie_names"])
            try:
                spec = SiteSpec(**merged)
                ZoneInfo(spec.timezone)
                if type(spec.quota_per_unit) not in (int, float) or not math.isfinite(spec.quota_per_unit) or spec.quota_per_unit <= 0:
                    raise ValueError
            except (TypeError, ValueError, KeyError, OverflowError):
                raise SafeUserError("invalid_site_configuration", "Invalid site configuration") from None
            # Re-applying SITES_JSON must not rotate a proxy cipher, invalidate
            # site checks, or make open account selections stale on every boot.
            if current is not None and current_spec == spec and current.enabled == enabled:
                return _site_view(current)
            if current_spec is not None and any(
                getattr(current_spec, field) != getattr(spec, field)
                for field in SiteSpec.__dataclass_fields__ if field not in {"key", "name"}
            ):
                self._assert_idle(session, current)
            model = SiteModel.from_spec(spec)
            if spec.proxy_url:
                if self.secret_box is None:
                    raise ValueError("SecretBox is required for proxy configuration")
                model.proxy_cipher = self.secret_box.encrypt({"proxy_url": spec.proxy_url})
                model.proxy_url = redact_url(spec.proxy_url)
            if current is None:
                current = model
                current.created_at = as_utc(self.clock())
            else:
                for field in SiteSpec.__dataclass_fields__:
                    setattr(current, field, getattr(model, field))
                current.proxy_cipher = model.proxy_cipher
            current.enabled = enabled
            current.updated_at = as_utc(self.clock())
            session.add(current)
            if current_spec is not None and current_spec.timezone != spec.timezone:
                # next_run_at is UTC but cron is site-local. Include paused and
                # legacy accounts; keep success, hold and retry history intact.
                linked = select(AccountModel).where(
                    (AccountModel.site_id == current.id) |
                    (AccountModel.site_id.is_(None) & (AccountModel.site_key == current.key))
                ).options(load_only(AccountModel.id, AccountModel.cron_expr, AccountModel.jitter_seconds))
                for account in session.exec(linked):
                    account.next_run_at = next_run_time(account, spec, current.updated_at)
                    account.updated_at = current.updated_at
            session.commit()
            session.refresh(current)
            return _site_view(current)

    def update_site_runtime(self, key: str, data: Mapping[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        """Update operator runtime settings (proxy, logout method, enabled) without altering seed origins."""
        values = {**dict(data or {}), **fields}
        allowed = {"proxy_url", "logout_method", "enabled"}
        if set(values) - allowed:
            raise ValueError("Unknown runtime site fields")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Invalid site key")
        with self.session_factory() as session:
            begin_immediate(session)
            current = session.exec(select(SiteModel).where(SiteModel.key == key)).first()
            if current is None:
                raise LookupError("Site not found")
            proxy_supplied = "proxy_url" in values and values["proxy_url"] != ""
            proxy = validate_proxy_url(values["proxy_url"]) if proxy_supplied else None
            sensitive = (
                "logout_method" in values and values["logout_method"] != current.logout_method
            ) or (proxy_supplied and (
                proxy is not None or current.proxy_url is not None or current.proxy_cipher is not None
            ))
            if sensitive:
                self._assert_idle(session, current)
            if "enabled" in values:
                if not isinstance(values["enabled"], bool):
                    raise ValueError("Enabled must be a boolean")
                current.enabled = values["enabled"]
            if "logout_method" in values:
                if values["logout_method"] not in {"GET", "POST"}:
                    raise ValueError("Invalid logout method")
                current.logout_method = values["logout_method"]
            if proxy_supplied:
                if proxy is None:
                    current.proxy_cipher = None
                    current.proxy_url = None
                else:
                    if self.secret_box is None:
                        raise ValueError("SecretBox is required for proxy configuration")
                    current.proxy_cipher = self.secret_box.encrypt({"proxy_url": proxy})
                    current.proxy_url = redact_url(proxy)
            current.updated_at = as_utc(self.clock())
            session.add(current)
            session.commit()
            session.refresh(current)
            return _site_view(current)
