"""D-08: DB outbox is authoritative; events only accelerate delivery.

Single-process deployment follows FINAL_PLAN. No runner or check-in service is
imported here. All retry state belongs to notification_outbox, not account runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from checkin_app.infra.db import session_factory as default_session_factory
from checkin_app.infra.models import NotificationOutboxModel, NotifyChannelModel
from checkin_app.notify._http import DeliveryError
from checkin_app.notify.feishu_app import FeishuAppSender
from checkin_app.notify.feishu_hook import FeishuWebhookSender
from checkin_app.notify.formatter import format_feishu_card, format_notification, should_notify
from checkin_app.notify.telegram import TelegramBot

_LOG = logging.getLogger(__name__)
_RETRY_MINUTES = (1, 5, 15, 60)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class NotificationDispatcher:
    def __init__(self, session_factory: Callable[[], Session] = default_session_factory,
                 secret_box: Any = None, event_bus: Any = None, *,
                 sender_factory: Callable | None = None, clock: Callable[[], datetime] | None = None,
                 tick_seconds: float = 5, batch_size: int = 100, transport: Any = None) -> None:
        if tick_seconds <= 0 or batch_size < 1:
            raise ValueError("Invalid notification polling settings")
        self.session_factory, self.secret_box, self.event_bus = session_factory, secret_box, event_bus
        self.sender_factory, self.transport = sender_factory, transport
        self.clock = clock or (lambda: datetime.now(UTC))
        self.tick_seconds, self.batch_size = tick_seconds, batch_size
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._event_task: asyncio.Task | None = None
        self._subscription = None
        self._senders: dict[int, tuple[str, Any]] = {}

    def _due(self):
        return select(NotificationOutboxModel).where(
            NotificationOutboxModel.status == "pending",
            (NotificationOutboxModel.next_retry_at == None) | (NotificationOutboxModel.next_retry_at <= _utc(self.clock())),  # noqa: E711
        ).order_by(NotificationOutboxModel.id).limit(self.batch_size)

    def _expand(self) -> None:
        """D-08: atomically assign/fan out each channel-less runner snapshot.

        [DECISION] reuse the source row for the first target, create one child
        per additional target in the same transaction. Never mutate payloads.
        Each target can then fail independently without resending successes.
        """
        with self.session_factory() as session:
            rows = session.exec(self._due()).all()
            channels = session.exec(select(NotifyChannelModel).where(NotifyChannelModel.enabled == True).order_by(NotifyChannelModel.id)).all()  # noqa: E712
            for row in rows:
                if row.channel_id is not None:
                    continue
                available = [c for c in channels if not row.channel_kind or c.kind == row.channel_kind]
                if not available:
                    row.status, row.last_error = "failed", "no_enabled_channel"
                else:
                    targets = [c for c in available if should_notify(row.payload, c.strategy)]
                    if not targets:
                        # [DECISION] the schema has only pending/sent/failed;
                        # machine-readable last_error distinguishes suppression.
                        row.status, row.last_error, row.sent_at = "sent", "policy_suppressed", _utc(self.clock())
                    else:
                        row.channel_id, row.channel_kind = targets[0].id, targets[0].kind
                        for channel in targets[1:]:
                            session.add(NotificationOutboxModel(
                                run_id=row.run_id, channel_id=channel.id, channel_kind=channel.kind,
                                payload=dict(row.payload), created_at=row.created_at,
                            ))
                session.add(row)
            session.commit()

    async def _sender(self, channel: NotifyChannelModel):
        # A digest invalidates cached tokens/clients when encrypted settings or
        # public configuration change. No plaintext is used in cache keys/logs.
        fingerprint = hashlib.sha256((channel.secret_cipher or b"") + json.dumps(channel.config, sort_keys=True).encode() + channel.kind.encode()).hexdigest()
        cached = self._senders.get(channel.id)
        if cached and cached[0] == fingerprint:
            return cached[1]
        if cached:
            await self._close_sender(cached[1])
            self._senders.pop(channel.id, None)
        try:
            secrets = self.secret_box.decrypt(channel.secret_cipher) if channel.secret_cipher is not None and self.secret_box is not None else {}
        except Exception:
            raise DeliveryError("通知配置解密失败") from None
        if self.sender_factory is not None:
            sender = self.sender_factory(channel, secrets)
            if inspect.isawaitable(sender):
                sender = await sender
        else:
            def required(*names: str) -> str:
                value = next((secrets.get(name) for name in names if secrets.get(name)), None)
                if not isinstance(value, str):
                    raise DeliveryError("通知密文配置不完整")
                return value

            if channel.kind in {"feishu_hook", "feishu_webhook", "feishu"}:
                sender = FeishuWebhookSender(required("webhook_url", "hook", "webhook"),
                                             secret=secrets.get("secret", secrets.get("sign_secret")), transport=self.transport)
            elif channel.kind == "feishu_app":
                app_id = channel.config.get("app_id") or secrets.get("app_id")
                if not isinstance(app_id, str) or not app_id:
                    raise DeliveryError("飞书应用配置不完整")
                sender = FeishuAppSender(app_id, required("app_secret"), transport=self.transport)
            elif channel.kind == "telegram":
                sender = TelegramBot(required("token", "bot_token"), transport=self.transport)
            else:
                raise DeliveryError("未知通知渠道类型")
        self._senders[channel.id] = (fingerprint, sender)
        return sender

    async def _deliver(self, channel: NotifyChannelModel, payload: dict) -> None:
        sender = await self._sender(channel)
        if channel.kind == "telegram":
            target = channel.config.get("chat_id")
            if target is None:
                raise DeliveryError("Telegram 通知目标未配置")
            await sender.sendMessage(target, format_notification(payload)["content"]["text"])
        elif channel.kind == "feishu_app":
            config = channel.config
            if config.get("chat_id"):
                target = {"chat_id": config["chat_id"]}
            elif config.get("open_id"):
                target = {"open_id": config["open_id"]}
            else:
                target = {"receive_id": config.get("receive_id"), "receive_id_type": config.get("receive_id_type")}
            if config.get("message_type", "interactive") in {"interactive", "card"}:
                await sender.send_card(card=format_feishu_card(payload), **target)
            else:
                await sender.send_text(text=format_notification(payload)["content"]["text"], **target)
        else:
            if channel.config.get("message_type", "text") in {"interactive", "card"}:
                await sender.send_card(format_feishu_card(payload))
            else:
                await sender.send_text(format_notification(payload)["content"]["text"])

    def _record(self, row_id: int, *, error: bool = False, suppressed: bool = False) -> None:
        with self.session_factory() as session:
            row = session.get(NotificationOutboxModel, row_id)
            if row is None or row.status != "pending":
                return
            if error:
                row.retry_count += 1
                # [DECISION] four *retries* after the initial attempt use all
                # specified delays. A fifth failure is terminal (D-08).
                row.last_error = "delivery_failed"
                if row.retry_count <= len(_RETRY_MINUTES):
                    row.next_retry_at = _utc(self.clock()) + timedelta(minutes=_RETRY_MINUTES[row.retry_count - 1])
                else:
                    row.status, row.next_retry_at = "failed", None
            else:
                row.status, row.sent_at, row.next_retry_at = "sent", _utc(self.clock()), None
                row.last_error = "policy_suppressed" if suppressed else None
            session.add(row)
            session.commit()

    async def tick(self) -> int:
        """Run a due batch; cancellation leaves pending rows recoverable."""
        async with self._lock:
            self._expand()
            with self.session_factory() as session:
                rows = list(session.exec(self._due()).all())
            for row in rows:
                try:
                    with self.session_factory() as session:
                        channel = session.get(NotifyChannelModel, row.channel_id)
                    if channel is None:
                        raise DeliveryError("通知渠道不存在")
                    if not channel.enabled or not should_notify(row.payload, channel.strategy):
                        self._record(row.id, suppressed=True)
                        continue
                    await self._deliver(channel, row.payload)
                except Exception:
                    # D-07/D-08: arbitrary third-party errors can contain tokens;
                    # never persist their text, traceback or request URL.
                    _LOG.warning("通知发送失败；仅重试通知 (outbox_id=%s)", row.id)
                    self._record(row.id, error=True)
                else:
                    self._record(row.id)
            return len(rows)

    process_pending = tick

    async def _listen(self) -> None:
        async for _ in self._subscription:
            self._wake.set()

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.tick()
            except Exception:
                _LOG.warning("通知发件箱轮询失败，等待下一轮")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.tick_seconds)
            except TimeoutError:
                pass

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if self.event_bus is not None:
            self._subscription = self.event_bus.subscribe("checkin_finished")
            self._event_task = asyncio.create_task(self._listen(), name="notification-events")
        self._task = asyncio.create_task(self._run(), name="notification-outbox")
        await asyncio.sleep(0)

    @staticmethod
    async def _close_sender(sender: Any) -> None:
        close = getattr(sender, "aclose", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result

    async def stop(self) -> None:
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None
        tasks = [task for task in (self._task, self._event_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = self._event_task = None
        for _, sender in self._senders.values():
            try:
                await self._close_sender(sender)
            except Exception:
                _LOG.warning("通知客户端关闭失败")
        self._senders.clear()
