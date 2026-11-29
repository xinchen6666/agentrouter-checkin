"""Shared Web/Bot business facades (D-01/D-03/D-05/D-07/D-08/D-12).

Database methods are synchronous and use short session_factory contexts. Only
execution methods await the injected runner; no facade calls a provider itself.
"""

from __future__ import annotations

import ipaddress
import random
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func
from sqlmodel import Session, select

from checkin_app.core.scheduler import as_utc, get_account_site, next_run_time, site_day_bounds, site_today, validate_cron
from checkin_app.infra.db import begin_immediate, session_factory as default_session_factory
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.session_codec import redact_url
from checkin_app.providers.types import BUILTIN_SITES, CheckinOutcome, CheckinStatus, CredentialBundle, SiteSpec

_ACCOUNT_FIELDS = frozenset({"site_id", "site_key", "name", "auth_type", "enabled", "cron_expr", "jitter_seconds", "proxy_override", "note"})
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
        raise ValueError("Invalid proxy URL") from None


def _run_summary(run: RunLogModel | None) -> dict[str, Any] | None:
    if run is None:
        return None
    # D-07: runner-persisted public data only; never load account.secret_cipher.
    return {
        "id": run.id, "account_id": run.account_id, "site_key": run.site_key,
        "status": run.status, "message": run.message, "trigger": run.trigger,
        "business_date": run.business_date, "provider_started_at": run.provider_started_at,
        "domain_used": run.domain_used, "balance_before": run.balance_before, "balance_after": run.balance_after,
        "reward": run.reward, "balance_delta": run.balance_delta, "usage": run.usage,
        "evidence": run.evidence, "traces": run.traces,
        "started_at": as_utc(run.started_at), "finished_at": as_utc(run.finished_at) if run.finished_at else None,
    }


def _account_view(account: AccountModel, site: SiteModel, latest: RunLogModel | None = None) -> dict[str, Any]:
    result = {
        "id": account.id, "site_id": site.id, "site_key": site.key, "site_name": site.name,
        "name": account.name, "auth_type": account.auth_type, "enabled": account.enabled,
        "cron_expr": account.cron_expr, "jitter_seconds": account.jitter_seconds, "timezone": site.timezone,
        "next_run_at": as_utc(account.next_run_at) if account.next_run_at else None,
        "last_run_at": as_utc(account.last_run_at) if account.last_run_at else None,
        "last_success_date": account.last_success_date, "last_status": account.last_status,
        "manual_hold": account.manual_hold, "consecutive_failures": account.consecutive_failures,
        "note": account.note, "has_credentials": bool(account.secret_cipher),
        "session_created_at": account.session_created_at,
        "latest_run": _run_summary(latest),
    }
    # D-07: a proxy URL may contain a password; the public facade masks userinfo.
    result["proxy_override"] = redact_url(account.proxy_override) if account.proxy_override else None
    return result


def _site_view(site: SiteModel) -> dict[str, Any]:
    values = asdict(site.to_spec())
    values.update(id=site.id, enabled=site.enabled, is_builtin=site.key in BUILTIN_SITES)
    values["proxy_url"] = redact_url(site.proxy_url) if site.proxy_url else None
    return values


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

    def _assert_idle(self, account: AccountModel) -> None:
        # [DECISION] replacing/deleting a running identity is refused so a stale
        # provider cannot roll its session into a newly bound credential bundle.
        if account.claim_token:
            if account.running_until is None or as_utc(account.running_until) > as_utc(self.clock()):
                raise ValueError("Account is currently running")
            # Expired owners are invalidated in this same transaction before a
            # new identity is written, so they cannot renew and overwrite it.
            if account.execution_phase == "submitted":
                raise ValueError("Interrupted execution requires recovery before identity changes")
            account.claim_token = account.claimed_at = account.running_until = None
            account.execution_phase = None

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
    def _validate(values: dict[str, Any]) -> None:
        if set(values) - _ACCOUNT_FIELDS:
            raise ValueError("Unknown account fields")
        if "name" in values:
            if not isinstance(values["name"], str) or not values["name"].strip():
                raise ValueError("Account name is required")
            values["name"] = values["name"].strip()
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

    def list_accounts(self, site_key: str | None = None) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            accounts = session.exec(select(AccountModel).order_by(AccountModel.id)).all()
            result = []
            for account in accounts:
                site = get_account_site(session, account)
                if site_key is not None and site.key != site_key:
                    continue
                latest = session.exec(
                    select(RunLogModel).where(RunLogModel.account_id == account.id)
                    .order_by(RunLogModel.started_at.desc(), RunLogModel.id.desc()).limit(1)
                ).first()
                result.append(_account_view(account, site, latest))
            return result

    def get_account(self, account_id: int) -> dict[str, Any]:
        with self.session_factory() as session:
            account = self._get(session, account_id)
            latest = session.exec(
                select(RunLogModel).where(RunLogModel.account_id == account_id)
                .order_by(RunLogModel.started_at.desc(), RunLogModel.id.desc()).limit(1)
            ).first()
            return _account_view(account, get_account_site(session, account), latest)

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
            cipher = self.secret_box.encrypt(payload)
        except Exception:
            raise ValueError("Unable to encrypt credentials") from None
        with self.session_factory() as session:
            account = AccountModel(**values, secret_cipher=cipher, created_at=now, updated_at=now)
            site = get_account_site(session, account)
            account.site_id, account.site_key = site.id, site.key
            account.next_run_at = next_run_time(account, site.to_spec(), now, rng=self.rng)
            session.add(account)
            session.commit()
            session.refresh(account)
            return _account_view(account, site)

    def update_account(self, account_id: int, data: Mapping[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        values = {**dict(data or {}), **fields}
        credential_value = values.pop("credentials", None)
        self._validate(values)
        with self.session_factory() as session:
            begin_immediate(session)
            account = self._get(session, account_id)
            sensitive = credential_value is not None or bool({"site_id", "site_key", "auth_type", "proxy_override"} & values.keys())
            if sensitive:
                self._assert_idle(account)
            old_site = get_account_site(session, account)
            old_raw = None
            if (credential_value is not None and "proxy_override" not in values) or (credential_value is None and "proxy_override" in values):
                try:
                    old_raw = self.secret_box.decrypt(account.secret_cipher)
                except Exception:
                    raise ValueError("Unable to read existing credentials") from None
            proxy_supplied = "proxy_override" in values
            new_proxy = values.pop("proxy_override", None)
            if "auth_type" in values and values["auth_type"] != account.auth_type and credential_value is None:
                # [DECISION] changing authentication mode requires its new bundle.
                raise ValueError("New authentication credentials are required")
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
                    raise ValueError("New site credentials are required")
                account.last_success_date = None
                account.last_status = None
                account.last_run_at = None
            if credential_value is not None:
                payload = self._credentials(credential_value, account.auth_type)
                # Connection settings survive an unrelated credential replacement.
                if not proxy_supplied:
                    payload["proxy_override"] = (old_raw or {}).get("proxy_override", account.proxy_override)
                try:
                    account.secret_cipher = self.secret_box.encrypt(payload)
                except Exception:
                    raise ValueError("Unable to encrypt credentials") from None
                account.auth_type = payload["auth_type"]
                account.session_created_at = None
                account.api_user = payload.get("api_user")
            if proxy_supplied:
                payload = self.secret_box.decrypt(account.secret_cipher)
                payload["proxy_override"] = new_proxy
                account.secret_cipher = self.secret_box.encrypt(payload)
                account.proxy_override = redact_url(new_proxy) if new_proxy else None
            if sensitive:
                account.credential_version += 1
            if {"cron_expr", "jitter_seconds", "site_id", "site_key"} & values.keys():
                account.next_run_at = next_run_time(account, site.to_spec(), self.clock(), rng=self.rng)
            account.updated_at = as_utc(self.clock())
            session.add(account)
            session.commit()
            session.refresh(account)
            return _account_view(account, site)

    def set_credentials(self, account_id: int, credentials: Any) -> dict[str, Any]:
        """D-07: Web form replacement; explicit clear_manual_hold is separate."""
        return self.update_account(account_id, credentials=credentials)

    def clear_manual_hold(self, account_id: int) -> dict[str, Any]:
        with self.session_factory() as session:
            begin_immediate(session)
            account = self._get(session, account_id)
            self._assert_idle(account)
            account.manual_hold = False
            account.consecutive_failures = 0
            site = get_account_site(session, account)
            account.next_run_at = next_run_time(account, site.to_spec(), self.clock(), rng=self.rng)
            account.updated_at = as_utc(self.clock())
            session.add(account)
            session.commit()
            return _account_view(account, site)

    def pause(self, account_id: int) -> dict[str, Any]:
        return self.update_account(account_id, enabled=False)

    def resume(self, account_id: int) -> dict[str, Any]:
        # [DECISION] resuming scheduling does not implicitly bypass manual_hold.
        return self.update_account(account_id, enabled=True)

    def delete_account(self, account_id: int) -> None:
        with self.session_factory() as session:
            begin_immediate(session)
            account = self._get(session, account_id)
            self._assert_idle(account)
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

    async def trigger_checkin(self, account_id: int, trigger: str = "manual") -> CheckinOutcome | str:
        return await self.runner.execute(account_id, trigger)

    async def trigger_all(self, site_key: str | None = None, trigger: str = "manual") -> list[dict[str, Any]]:
        """D-12: await accounts one at a time; runner owns the optional site gap."""
        with self.session_factory() as session:
            accounts = session.exec(select(AccountModel).where(AccountModel.enabled == True, AccountModel.manual_hold == False).order_by(AccountModel.id)).all()  # noqa: E712
            ids = []
            for account in accounts:
                site = get_account_site(session, account)
                if site.enabled and (site_key is None or site.key == site_key):
                    ids.append(account.id)
        results = []
        for account_id in ids:
            result = await self.trigger_checkin(account_id, trigger)
            results.append({"account_id": account_id, "status": result.status.value if isinstance(result, CheckinOutcome) else result, "message": result.message if isinstance(result, CheckinOutcome) else result})
        return results

    def get_run_history(self, account_id: int, limit: int = 50) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("History limit must be between 1 and 1000")
        with self.session_factory() as session:
            if session.get(AccountModel, account_id) is None:
                raise LookupError("Account not found")
            runs = session.exec(select(RunLogModel).where(RunLogModel.account_id == account_id).order_by(RunLogModel.started_at.desc(), RunLogModel.id.desc()).limit(limit)).all()
            return [_run_summary(run) for run in runs]

    def get_stats(self) -> dict[str, Any]:
        """D-01/D-05: each site's own today; cumulative confirmed reward only."""
        now = as_utc(self.clock())
        totals = {"success": 0, "failed": 0, "unverified": 0, "manual_required": 0, "reward": 0.0}
        by_site: dict[str, Any] = {}
        with self.session_factory() as session:
            for site in session.exec(select(SiteModel).order_by(SiteModel.key)).all():
                spec = site.to_spec()
                start, end = site_day_bounds(spec, now)
                runs = session.exec(select(RunLogModel).where(RunLogModel.site_key == site.key, ((RunLogModel.business_date == site_today(spec, now)) | ((RunLogModel.business_date == None) & (RunLogModel.started_at >= start) & (RunLogModel.started_at < end))))).all()
                item = {"site_key": site.key, "site_name": site.name, "date": start.astimezone(ZoneInfo(spec.timezone)).date().isoformat(), "timezone": spec.timezone, "success": 0, "failed": 0, "unverified": 0, "manual_required": 0, "reward": 0.0}
                for run in runs:
                    status = "success" if run.status in {"success", "already"} else run.status
                    if status in item:
                        item[status] += 1
                    item["reward"] += run.reward
                for key in totals:
                    totals[key] += item[key]
                item["total_reward"] = float(session.exec(select(func.coalesce(func.sum(RunLogModel.reward), 0)).where(RunLogModel.site_key == site.key)).one())
                by_site[site.key] = item
            total_reward = float(session.exec(select(func.coalesce(func.sum(RunLogModel.reward), 0))).one())
        return {**totals, "total_reward": total_reward, "sites": by_site}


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
        raise ValueError("Site URL must be an HTTPS domain without credentials, query or path") from None


class SiteService:
    """D-03/D-04/D-09: explicit validated custom origins; seeds stay authoritative."""

    def __init__(self, session_factory: Callable[[], Session] = default_session_factory, secret_box: SecretBox | None = None, *, clock: Callable[[], datetime] | None = None) -> None:
        self.session_factory = session_factory
        self.secret_box = secret_box
        self.clock = clock or (lambda: datetime.now(UTC))

    def list_sites(self) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            return [_site_view(site) for site in session.exec(select(SiteModel).order_by(SiteModel.key)).all()]

    def upsert_custom_site(self, site: SiteSpec | Mapping[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        values = {**(asdict(site) if isinstance(site, SiteSpec) else dict(site or {})), **fields}
        key = values.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", key):
            raise ValueError("Invalid site key")
        if key in BUILTIN_SITES:
            # [DECISION] builtin protocol configuration is owned by infra seeds.
            raise ValueError("Builtin sites cannot be replaced by a custom site")
        if set(values) - (set(SiteSpec.__dataclass_fields__) | {"enabled"}):
            raise ValueError("Unknown site fields")
        with self.session_factory() as session:
            begin_immediate(session)
            current = session.exec(select(SiteModel).where(SiteModel.key == key)).first()
            if current and current.proxy_cipher is not None and self.secret_box is None:
                raise ValueError("SecretBox is required to preserve proxy configuration")
            merged = {**(asdict(current.to_spec(self.secret_box)) if current else {}), **values}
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
                if spec.quota_per_unit <= 0:
                    raise ValueError
            except (TypeError, ValueError, KeyError):
                raise ValueError("Invalid site configuration") from None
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
            if "enabled" in values:
                if not isinstance(values["enabled"], bool):
                    raise ValueError("Enabled must be a boolean")
                current.enabled = values["enabled"]
            if "logout_method" in values:
                if values["logout_method"] not in {"GET", "POST"}:
                    raise ValueError("Invalid logout method")
                current.logout_method = values["logout_method"]
            if "proxy_url" in values and values["proxy_url"] != "":
                proxy = validate_proxy_url(values["proxy_url"])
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
