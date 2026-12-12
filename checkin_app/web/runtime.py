"""Single-process application assembly without changing the accepted layers."""

from __future__ import annotations

import fcntl
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session, select

from checkin_app.bot.commands import BotAdminGate, CommandRouter
from checkin_app.bot.feishu_ws import FeishuBotService
from checkin_app.bot.telegram_poll import TelegramPollService
from checkin_app.core.events import AsyncEventBus
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.scheduler import CheckinScheduler
from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.core.site_health import SiteHealthService
from checkin_app.core.notifications import NOTIFICATION_SEED_KEYS, NotificationService
from checkin_app.infra.auto_backup import AutoBackup
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AppSettingModel, NotifyChannelModel, utcnow
from checkin_app.infra.secrets import SecretBox
from checkin_app.notify.dispatcher import NotificationDispatcher
from checkin_app.web.session import AdminAuthStore
from checkin_app.web.settings import WebSettings

_LOG = logging.getLogger(__name__)


class InstanceLock:
    """Hold a flock for the entire lifespan; keep the inode on shutdown."""

    def __init__(self, path: Path) -> None:
        self.path, self.fd = path, None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
        except OSError:
            os.close(fd)
            raise RuntimeError("Another checkin Web instance owns INSTANCE_LOCK_PATH") from None
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


@dataclass
class WebServices:
    account_service: Any
    checkin_service: Any
    site_service: Any
    admin_gate: Any
    notification_service: Any = None
    admin_auth_store: Any = None
    site_health: SiteHealthService | None = None


@dataclass
class ApplicationRuntime:
    services: WebServices
    engine: Engine
    scheduler: Any
    dispatcher: Any
    bots: list[Any] = field(default_factory=list)
    command_router: Any = None
    auto_backup: AutoBackup | None = None
    _started: list[Any] = field(default_factory=list, init=False)

    def _background_services(self) -> list[Any]:
        tasks = [self.dispatcher, self.scheduler, *self.bots]
        if self.auto_backup is not None:
            tasks.append(self.auto_backup)
        if self.services.site_health is not None:
            # stop() also drains manual probes when background tasks are off.
            tasks.append(self.services.site_health)
        return tasks

    async def start(self) -> None:
        # Stop producers before the dispatcher so no cancelled provider leaves a
        # live Bot/Scheduler task using a closed database or notification client.
        for service in self._background_services():
            self._started.append(service)
            await service.start()

    async def stop(self) -> None:
        try:
            # Constructors may allocate HTTP clients before any start() call.
            # Close every component, including those skipped after startup failure.
            for service in reversed(self._background_services()):
                try:
                    await service.stop()
                except Exception:
                    _LOG.warning("Application background service shutdown failed")
            try:
                if self.command_router is not None:
                    await self.command_router.stop()
            finally:
                # Accepted manual jobs also exist when automatic scheduling is off.
                # Even if a reply waiter cannot stop, collect business jobs before
                # disposing the DB; uncertain submissions must be persisted first.
                await self.services.checkin_service.stop()
                self._started.clear()
        finally:
            self.engine.dispose()


def _configure_sites(settings: WebSettings, sites: SiteService) -> None:
    if not settings.sites_json or not settings.sites_json.get_secret_value().strip():
        return
    try:
        specs = json.loads(settings.sites_json.get_secret_value())
        if not isinstance(specs, list) or any(not isinstance(spec, dict) for spec in specs):
            raise ValueError
        for spec in specs:
            sites.upsert_custom_site(spec)
    except Exception:
        raise ValueError("SITES_JSON must contain valid custom SiteService configurations") from None


def _configure_notifications(settings: WebSettings, factory, box: SecretBox) -> None:
    """Reconcile immutable env seeds; Web edits/deletions survive restarts.

    Seed metadata contains only a channel ID and a tombstone, never secrets.
    Looking up channels by display name would recreate a Web-renamed channel
    and silently deliver twice. A deleted seed must not be recreated either.
    """
    from checkin_app.infra.db import begin_immediate

    configured: dict[str, tuple[str, dict, dict]] = {}
    if settings.feishu_webhook_url and settings.feishu_webhook_url.get_secret_value():
        configured["env:feishu_hook"] = ("feishu_hook", {}, {
            "webhook_url": settings.feishu_webhook_url.get_secret_value(),
            "secret": settings.feishu_webhook_secret.get_secret_value() if settings.feishu_webhook_secret else None,
        })
    if settings.feishu_app_id and (settings.feishu_chat_id or settings.feishu_open_id):
        target = {"chat_id": settings.feishu_chat_id} if settings.feishu_chat_id else {"open_id": settings.feishu_open_id}
        configured["env:feishu_app"] = ("feishu_app", {"app_id": settings.feishu_app_id, **target}, {
            "app_secret": settings.feishu_app_secret.get_secret_value(),
        })
    if settings.telegram_bot_token and settings.telegram_bot_token.get_secret_value() and settings.telegram_chat_id:
        configured["env:telegram"] = ("telegram", {"chat_id": settings.telegram_chat_id}, {
            "token": settings.telegram_bot_token.get_secret_value(),
            "proxy_url": settings.telegram_proxy_url.get_secret_value() if settings.telegram_proxy_url else None,
        })
    with factory() as session:
        begin_immediate(session)
        channels = session.exec(select(NotifyChannelModel).order_by(NotifyChannelModel.id)).all()
        by_id = {channel.id: channel for channel in channels}
        for key in sorted(NOTIFICATION_SEED_KEYS):
            name = "env:" + key.rsplit(":", 1)[1]
            seed = session.get(AppSettingModel, key)
            if seed is not None:
                metadata = seed.value
                if not isinstance(metadata, dict) or metadata.get("suppressed") is not False:
                    continue  # Corrupt metadata also fails closed, never reseeds.
                identifier = metadata.get("channel_id")
                channel = by_id.get(identifier) if type(identifier) is int else None
                if channel is None:
                    seed.value = {"channel_id": None, "suppressed": True}
                    seed.updated_at = utcnow()
                    session.add(seed)
                    continue
            else:
                # Adopt legacy env rows once, before any Web rename is possible.
                channel = next((item for item in channels if item.name == name), None)
                if channel is None:
                    if name not in configured:
                        continue
                    channel = NotifyChannelModel(name=name, kind=configured[name][0])
                    session.add(channel)
                    session.flush()
                seed = AppSettingModel(key=key, value={"channel_id": channel.id, "suppressed": False})
                session.add(seed)
            if channel.config.get("managed_by") == "web":
                continue  # Web configuration is authoritative, even if env remains.
            if name not in configured:
                channel.enabled = False
            else:
                kind, public, secret = configured[name]
                channel.kind, channel.config = kind, public
                channel.secret_cipher = box.encrypt(secret)
                if "notify_strategy" in settings.model_fields_set or channel not in channels:
                    channel.strategy = settings.notify_strategy
                # A new default must not rewrite an existing stored policy unless
                # the operator explicitly supplies NOTIFY_STRATEGY.
                channel.enabled = True
            channel.updated_at = utcnow()
            session.add(channel)
        session.commit()


def _has_encrypted_data(engine) -> bool:
    from sqlalchemy import inspect, text
    with engine.connect() as connection:
        existing = set(inspect(connection).get_table_names())
        for table in ("accounts", "notify_channels", "app_settings"):
            if table in existing and connection.execute(text(f"SELECT 1 FROM {table} WHERE secret_cipher IS NOT NULL LIMIT 1")).first():
                return True
        if "sites" in existing and "proxy_cipher" in {c["name"] for c in inspect(connection).get_columns("sites")}:
            return connection.execute(text("SELECT 1 FROM sites WHERE proxy_cipher IS NOT NULL LIMIT 1")).first() is not None
    return False


def build_runtime(settings: WebSettings) -> ApplicationRuntime:
    engine = create_db_engine(settings.db_url)
    try:
        box = SecretBox(settings.secret_key_path, create=not _has_encrypted_data(engine))
        init_db(engine, box)
        factory = lambda: Session(engine, expire_on_commit=False)
        events = AsyncEventBus()
        runner = CheckinRunner(factory, box, events)
        accounts = AccountService(factory, box)
        checkins = CheckinService(factory, runner)
        checkins.recover_batches()
        sites = SiteService(factory, box)
        gate = BotAdminGate(factory)
        _configure_sites(settings, sites)
        _configure_notifications(settings, factory, box)
        router = CommandRouter(accounts, checkins, sites, gate)
        bots = []
        if settings.feishu_app_id:
            bots.append(FeishuBotService(settings.feishu_app_id, settings.feishu_app_secret.get_secret_value(), router))
        if settings.telegram_bot_token and settings.telegram_bot_token.get_secret_value():
            bots.append(TelegramPollService(settings.telegram_bot_token.get_secret_value(), router,
                                           proxy=settings.telegram_proxy_url.get_secret_value() if settings.telegram_proxy_url else None))
        dispatcher = NotificationDispatcher(factory, box, events)
        notifications = NotificationService(factory, box, dispatcher)
        auth_store = AdminAuthStore(factory, box)
        backup = None
        if settings.background_tasks_enabled and settings.auto_backup_enabled:
            backup = AutoBackup(Path(engine.url.database), settings.auto_backup_time, settings.auto_backup_keep)
        health = SiteHealthService(factory, box,
                                   enabled=settings.background_tasks_enabled and settings.site_health_enabled,
                                   interval_minutes=settings.site_health_interval_minutes)
        return ApplicationRuntime(
            WebServices(accounts, checkins, sites, gate, notifications,
                        admin_auth_store=auth_store, site_health=health), engine,
            CheckinScheduler(factory, runner), dispatcher, bots, router, auto_backup=backup,
        )
    except Exception:
        engine.dispose()
        raise
