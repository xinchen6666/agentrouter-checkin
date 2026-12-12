"""Encrypted notification-channel settings shared by Web and runtime assembly.

Only safe projections leave this facade. A channel test is an explicitly requested
single delivery, never a check-in or a synthetic run/outbox entry.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, or_, update
from sqlmodel import Session, select

from checkin_app.core.digests import DEFAULT_TIME, digest_config
from checkin_app.core.errors import SafeUserError
from checkin_app.core.services import validate_proxy_url
from checkin_app.infra.db import begin_immediate, session_factory as default_session_factory
from checkin_app.infra.models import AppSettingModel, DailyDigestModel, NotificationOutboxModel, NotifyChannelModel
from checkin_app.providers.session_codec import redact_url

KINDS = frozenset({"feishu_hook", "feishu_app", "telegram"})
STRATEGIES = frozenset({"always", "fail_only", "on_change"})
_FAILURE_ERROR_CODES = frozenset({"delivery_failed", "no_enabled_channel", "channel_deleted", "digest_expired"})
_MAX_WINDOW_HOURS = 24 * 365
# Immutable startup seed identities are deliberately restricted to our three
# channel types; unrelated application settings must never be rewritten here.
NOTIFICATION_SEED_KEYS = frozenset(f"notification_seed:env:{kind}" for kind in KINDS)
_SECRET_FIELDS = {
    "feishu_hook": frozenset({"webhook_url", "secret"}),
    "feishu_app": frozenset({"app_secret"}),
    "telegram": frozenset({"token", "proxy_url"}),
}
_PUBLIC_FIELDS = {
    "feishu_hook": frozenset({"message_type"}),
    "feishu_app": frozenset({"app_id", "chat_id", "open_id", "message_type"}),
    "telegram": frozenset({"chat_id"}),
}
_COMMON_FIELDS = frozenset({"name", "kind", "enabled", "strategy", "clear_fields", "expected_revision", "daily_mode", "daily_time"})


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _safe_error_code(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value in _FAILURE_ERROR_CODES:
        return value
    if value == "policy_suppressed":
        return None
    return "delivery_failed"


def _empty_channel_delivery() -> dict[str, Any]:
    return {
        "sent": 0,
        "suppressed": 0,
        "pending": 0,
        "failed": 0,
        "last_error": None,
        "last_failed_at": None,
        "next_retry_at": None,
    }


def _string(value: Any, *, maximum: int = 8192, strip: bool = True) -> str:
    if not isinstance(value, str) or len(value) > maximum or any(unicodedata.category(char) == "Cc" for char in value):
        raise SafeUserError("invalid_notification_config", "Invalid notification configuration")
    return value.strip() if strip else value


def validate_webhook_url(value: str) -> str:
    """A webhook URL is a credential, not an arbitrary outbound/SSRF endpoint."""
    try:
        value = _string(value)
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname not in {"open.feishu.cn", "open.larksuite.com"}
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 443} or parsed.query or parsed.fragment
                or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+", parsed.path)):
            raise ValueError
        return value
    except (ValueError, UnicodeError):
        raise SafeUserError("invalid_webhook_url", "Invalid Feishu webhook URL") from None


def _revision(channel: NotifyChannelModel) -> str:
    public = json.dumps({"name": channel.name, "kind": channel.kind, "enabled": channel.enabled,
                         "strategy": channel.strategy, "config": channel.config,
                         "updated_at": str(channel.updated_at)}, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256((channel.secret_cipher or b"") + public).hexdigest()


class NotificationService:
    def __init__(self, session_factory=default_session_factory, secret_box=None, dispatcher=None, *, clock=None) -> None:
        if secret_box is None:
            raise ValueError("A SecretBox is required")
        self.session_factory, self.secret_box, self.dispatcher = session_factory, secret_box, dispatcher
        self.clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def _get(session: Session, channel_id: int) -> NotifyChannelModel:
        channel = session.get(NotifyChannelModel, channel_id)
        if channel is None:
            raise LookupError("Notification channel not found")
        return channel

    def _secrets(self, channel: NotifyChannelModel) -> dict:
        try:
            value = self.secret_box.decrypt(channel.secret_cipher) if channel.secret_cipher is not None else {}
            if not isinstance(value, dict):
                raise ValueError
            return value
        except Exception:
            raise SafeUserError("credentials_unreadable", "Unable to read notification credentials") from None

    def _delivery_summary(
        self,
        session: Session,
        *,
        window_hours: int | float = 24,
        channel_id: int | None = None,
    ) -> dict[str, Any]:
        if isinstance(window_hours, bool) or not isinstance(window_hours, (int, float)) or not math.isfinite(window_hours) or not 0 < window_hours <= _MAX_WINDOW_HOURS:
            raise SafeUserError("invalid_window_hours", "Invalid delivery summary window")
        now = _utc(self.clock())
        cutoff = now - timedelta(hours=float(window_hours))
        # Widen SQL pre-filter by 15 hours so legacy/non-UTC offset text timestamps
        # (UTC-12..UTC+14) are never missed by SQLite lexical comparison; Python
        # enforces the exact UTC cutoff below.
        cutoff_sql = cutoff - timedelta(hours=15)
        # Project only lightweight status/timestamp columns; never load payload or secrets.
        def statuses(model):
            effective = func.coalesce(model.last_attempt_at, model.sent_at, model.created_at)
            query = select(model.id, model.channel_id, model.status, model.last_error, model.created_at,
                           model.sent_at, model.next_retry_at, model.last_attempt_at).where(
                               or_(model.status == "pending", effective >= cutoff_sql))
            if channel_id is not None:
                query = query.where(model.channel_id == channel_id)
            return query

        rows = session.execute(statuses(NotificationOutboxModel).union_all(statuses(DailyDigestModel)))

        summary: dict[str, Any] = {
            "sent": 0,
            "suppressed": 0,
            "pending": 0,
            "failed": 0,
            "unassigned_failed": 0,
            "channels": {},
        }
        latest_error_rank: dict[int, tuple[datetime, int]] = {}

        def channel_bucket(cid: int) -> dict[str, Any]:
            bucket = summary["channels"].get(cid)
            if bucket is None:
                bucket = _empty_channel_delivery()
                summary["channels"][cid] = bucket
            return bucket

        def record_channel_error(cid: int, code: str, rank_at: datetime, row_id: int, attempt_at: datetime | None) -> None:
            bucket = channel_bucket(cid)
            rank = (rank_at, row_id)
            previous = latest_error_rank.get(cid)
            if previous is None or rank >= previous:
                latest_error_rank[cid] = rank
                bucket["last_error"] = code
            if attempt_at is not None:
                if bucket["last_failed_at"] is None or attempt_at > bucket["last_failed_at"]:
                    bucket["last_failed_at"] = attempt_at

        for row_id, cid, status, last_error, created_at, sent_at, next_retry_at, last_attempt_at in rows:
            row_id_int = int(row_id or 0)
            created_utc = _utc(created_at) if created_at is not None else now
            sent_utc = _utc(sent_at) if sent_at is not None else None
            attempt_utc = _utc(last_attempt_at) if last_attempt_at is not None else None
            retry_utc = _utc(next_retry_at) if next_retry_at is not None else None

            if status == "pending":
                summary["pending"] += 1
                if cid is not None:
                    bucket = channel_bucket(cid)
                    bucket["pending"] += 1
                    if retry_utc is not None and (bucket["next_retry_at"] is None or retry_utc < bucket["next_retry_at"]):
                        bucket["next_retry_at"] = retry_utc
                    error_code = _safe_error_code(last_error)
                    if error_code is not None:
                        # Legacy rows without last_attempt_at keep last_failed_at as None.
                        record_channel_error(cid, error_code, attempt_utc or created_utc, row_id_int, attempt_utc)
                continue

            event_at = attempt_utc or sent_utc or created_utc
            if event_at < cutoff:
                continue

            if status == "sent":
                if last_error == "policy_suppressed":
                    summary["suppressed"] += 1
                    if cid is not None:
                        channel_bucket(cid)["suppressed"] += 1
                else:
                    summary["sent"] += 1
                    if cid is not None:
                        channel_bucket(cid)["sent"] += 1
            elif status == "failed":
                summary["failed"] += 1
                if cid is None:
                    summary["unassigned_failed"] += 1
                else:
                    bucket = channel_bucket(cid)
                    bucket["failed"] += 1
                    error_code = _safe_error_code(last_error) or "delivery_failed"
                    # Never fabricate last_failed_at from created_at on legacy rows.
                    record_channel_error(cid, error_code, event_at, row_id_int, attempt_utc)

        return summary

    def get_delivery_summary(self, window_hours: int | float = 24) -> dict[str, Any]:
        """Read-only delivery health summary without loading payloads or secrets."""
        with self.session_factory() as session:
            return self._delivery_summary(session, window_hours=window_hours)

    def _view(self, channel: NotifyChannelModel, *, delivery: dict[str, Any] | None = None) -> dict:
        # Legacy/invalid ciphertext can be displayed without exposing or silently
        # overwriting it; editing such a row requires an explicit repair instead.
        readable = True
        try:
            secrets = self._secrets(channel)
        except ValueError:
            secrets, readable = {}, False
        allowed = _PUBLIC_FIELDS.get(channel.kind, frozenset())
        config = {key: channel.config[key] for key in allowed if key in channel.config}
        has_secret = {key: bool(secrets.get(key)) for key in _SECRET_FIELDS.get(channel.kind, frozenset())}
        proxy = None
        if isinstance(secrets.get("proxy_url"), str):
            try:
                proxy = redact_url(secrets["proxy_url"])
            except (ValueError, UnicodeError):
                pass
        return {"id": channel.id, "name": channel.name, "kind": channel.kind, "enabled": channel.enabled,
                "strategy": channel.strategy, "config": config, "has_secret": has_secret,
                "daily_mode": channel.config.get("daily_mode", "off"),
                "daily_time": channel.config.get("daily_time", DEFAULT_TIME),
                "proxy_url": proxy, "credentials_readable": readable, "revision": _revision(channel),
                "managed_by": channel.config.get("managed_by", "env" if channel.name.startswith("env:") else "legacy"),
                "delivery": dict(delivery) if delivery is not None else _empty_channel_delivery()}

    def list_channels(self) -> list[dict]:
        with self.session_factory() as session:
            channels = session.exec(select(NotifyChannelModel).order_by(NotifyChannelModel.id)).all()
            delivery_map = self._delivery_summary(session)["channels"] if channels else {}
            return [self._view(channel, delivery=delivery_map.get(channel.id)) for channel in channels]

    def get_channel(self, channel_id: int) -> dict:
        with self.session_factory() as session:
            channel = self._get(session, channel_id)
            delivery_map = self._delivery_summary(session, channel_id=channel.id)["channels"]
            return self._view(channel, delivery=delivery_map.get(channel.id))

    def _apply(self, channel: NotifyChannelModel, values: dict, *, create: bool) -> None:
        kind = values.get("kind", channel.kind)
        if kind not in KINDS or (not create and kind != channel.kind):
            raise SafeUserError("invalid_channel_kind", "Invalid notification channel kind")
        if set(values) - (_COMMON_FIELDS | _PUBLIC_FIELDS[kind] | _SECRET_FIELDS[kind]):
            raise SafeUserError("unknown_fields", "Unknown notification configuration fields")
        if "name" in values:
            name = _string(values["name"], maximum=120)
            if not name:
                raise SafeUserError("invalid_channel_name", "Notification channel name is required")
            # New names cannot impersonate environment-managed seed identities.
            if name.startswith("env:") and (create or name != channel.name):
                raise SafeUserError("reserved_channel_name", "Reserved notification channel name")
            channel.name = name
        if not channel.name:
            channel.name = {"feishu_hook": "飞书群机器人", "feishu_app": "飞书应用", "telegram": "Telegram"}[kind]
        was_enabled = channel.enabled
        if "enabled" in values:
            if not isinstance(values["enabled"], bool):
                raise SafeUserError("invalid_enabled", "Enabled must be a boolean")
            channel.enabled = values["enabled"]
        strategy = values.get("strategy", channel.strategy)
        if strategy not in STRATEGIES:
            raise SafeUserError("invalid_strategy", "Invalid notification strategy")
        channel.kind, channel.strategy = kind, strategy
        secret = {} if create else self._secrets(channel)
        public = {key: value for key, value in channel.config.items() if key in _PUBLIC_FIELDS[kind]}
        for key in _PUBLIC_FIELDS[kind] & values.keys():
            value = _string(values[key], maximum=256)
            if value:
                public[key] = value
            else:
                public.pop(key, None)
        if kind == "telegram" and public.get("chat_id") and not re.fullmatch(r"(?:-?[0-9]{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31})", public["chat_id"]):
            raise SafeUserError("invalid_target", "Invalid Telegram notification target")
        if kind == "feishu_app":
            if public.get("app_id") and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", public["app_id"]):
                raise SafeUserError("invalid_app_id", "Invalid Feishu application ID")
            for field, prefix in (("chat_id", "oc_"), ("open_id", "ou_")):
                if public.get(field) and not re.fullmatch(prefix + r"[A-Za-z0-9_-]{1,128}", public[field]):
                    raise SafeUserError("invalid_target", "Invalid Feishu notification target")
        if public.get("message_type", "text") not in {"text", "interactive", "card"}:
            raise SafeUserError("invalid_message_type", "Invalid notification message type")
        if kind == "feishu_app" and public.get("chat_id") and public.get("open_id"):
            raise SafeUserError("incomplete_configuration", "Only one Feishu notification target is allowed")
        clear = values.get("clear_fields", [])
        if not isinstance(clear, (list, tuple)) or any(not isinstance(key, str) or key not in _SECRET_FIELDS[kind] for key in clear):
            raise SafeUserError("invalid_clear_fields", "Invalid notification clear fields")
        for key in clear:
            secret.pop(key, None)
        for key in _SECRET_FIELDS[kind] & values.keys():
            value = _string(values[key], strip=key not in {"secret", "app_secret"})
            if not value:
                continue  # Blank write-only form fields preserve existing values.
            if key in clear:
                raise SafeUserError("conflicting_secret_clear", "A secret cannot be replaced and cleared together")
            if key == "webhook_url":
                value = validate_webhook_url(value)
            elif key == "proxy_url":
                try:
                    value = validate_proxy_url(value)
                except ValueError:
                    raise SafeUserError("invalid_proxy", "Invalid proxy URL") from None
            elif key == "token" and not re.fullmatch(r"[A-Za-z0-9_:.-]+", value):
                raise SafeUserError("invalid_token", "Invalid Telegram token")
            secret[key] = value
        # Revalidate preserved credentials, including environment-owned rows that
        # are explicitly adopted by the Web. Never widen token destinations.
        if secret.get("webhook_url"):
            validate_webhook_url(secret["webhook_url"])
        if secret.get("proxy_url"):
            try:
                validate_proxy_url(secret["proxy_url"])
            except ValueError:
                raise SafeUserError("invalid_proxy", "Invalid proxy URL") from None
        required_secret = {"feishu_hook": ("webhook_url",), "feishu_app": ("app_secret",), "telegram": ("token",)}[kind]
        required_public = {"feishu_hook": (), "feishu_app": ("app_id",), "telegram": ("chat_id",)}[kind]
        if channel.enabled and (any(not secret.get(key) for key in required_secret)
                                or any(not public.get(key) for key in required_public)
                                or (kind == "feishu_app" and not (public.get("chat_id") or public.get("open_id")))):
            raise SafeUserError("incomplete_configuration", "Enabled notification channel requires credentials and target")
        public.update(digest_config(channel.config, values, _utc(self.clock()), reactivate=not was_enabled))
        public["managed_by"] = "web"
        channel.config = public
        try:
            channel.secret_cipher = self.secret_box.encrypt(secret) if secret else None
        except Exception:
            raise SafeUserError("encryption_failed", "Unable to encrypt notification credentials") from None
        channel.updated_at = _utc(self.clock())

    def create_channel(self, data: Mapping[str, Any] | None = None, **fields: Any) -> dict:
        values = {**dict(data or {}), **fields}
        kind = values.get("kind")
        if kind not in KINDS:
            raise SafeUserError("invalid_channel_kind", "Invalid notification channel kind")
        now = _utc(self.clock())
        with self.session_factory() as session:
            begin_immediate(session)
            channel = NotifyChannelModel(kind=kind, strategy="always", created_at=now, updated_at=now)
            self._apply(channel, values, create=True)
            session.add(channel)
            session.commit()
            session.refresh(channel)
            return self._view(channel, delivery=_empty_channel_delivery())

    def update_channel(self, channel_id: int, data: Mapping[str, Any] | None = None, **fields: Any) -> dict:
        values = {**dict(data or {}), **fields}
        with self.session_factory() as session:
            begin_immediate(session)
            channel = self._get(session, channel_id)
            expected = values.get("expected_revision")
            if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected) or not hmac.compare_digest(expected, _revision(channel))):
                raise SafeUserError("revision_conflict", "Notification channel changed; reload before editing")
            before = channel.config
            self._apply(channel, values, create=False)
            # Never forward an old aggregate to an edited destination. Cancel
            # queued retries transactionally even if the channel is re-enabled
            # before the next dispatcher tick. Do not release today's slot.
            target_changed = any(before.get(k) != channel.config.get(k) for k in ("app_id", "open_id", "chat_id"))
            if (not channel.enabled or "daily_mode" not in channel.config or target_changed
                    or values.get("webhook_url") or values.get("token")):
                now = _utc(self.clock())
                session.execute(update(DailyDigestModel).where(
                    DailyDigestModel.channel_id == channel_id, DailyDigestModel.status == "pending",
                ).values(status="sent", last_error="policy_suppressed", last_attempt_at=now, sent_at=now, next_retry_at=None))
            session.add(channel)
            session.commit()
            session.refresh(channel)
            delivery_map = self._delivery_summary(session, channel_id=channel.id)["channels"]
            return self._view(channel, delivery=delivery_map.get(channel.id))

    def delete_channel(self, channel_id: int, *, expected_revision: str | None = None) -> None:
        with self.session_factory() as session:
            begin_immediate(session)
            channel = self._get(session, channel_id)
            if expected_revision is not None and (not isinstance(expected_revision, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_revision) or not hmac.compare_digest(expected_revision, _revision(channel))):
                raise SafeUserError("revision_conflict", "Notification channel changed; reload before deleting")
            now = _utc(self.clock())
            # A renamed/adopted environment channel retains its startup seed
            # identity in non-sensitive AppSetting metadata. Tombstone matching
            # seeds atomically with the delete so a restart cannot recreate it.
            for seed in session.exec(select(AppSettingModel).where(AppSettingModel.key.in_(NOTIFICATION_SEED_KEYS))).all():
                mapping = seed.value
                identifier = mapping.get("channel_id") if isinstance(mapping, dict) else None
                if type(identifier) is int and identifier == channel.id:
                    seed.value = {"channel_id": None, "suppressed": True}
                    seed.updated_at = now
                    session.add(seed)
            for model in (NotificationOutboxModel, DailyDigestModel):
                session.execute(update(model).where(model.channel_id == channel_id, model.status == "pending").values(
                    status="failed", last_error="channel_deleted", next_retry_at=None, last_attempt_at=now))
                session.execute(update(model).where(model.channel_id == channel_id).values(channel_id=None))
            session.delete(channel)
            session.commit()

    async def test_channel(self, channel_id: int) -> dict:
        # The same dispatcher lock serializes test deliveries and normal sends;
        # an independent single-use client prevents tests changing retry policy.
        dispatcher = self.dispatcher
        owned = dispatcher is None
        if owned:
            from checkin_app.notify.dispatcher import NotificationDispatcher
            dispatcher = NotificationDispatcher(self.session_factory, self.secret_box, clock=self.clock)
        try:
            await dispatcher.test_channel(channel_id)
            return {"status": "sent", "message": "测试通知已发送；请在目标会话确认。"}
        finally:
            if owned:
                await dispatcher.stop()
