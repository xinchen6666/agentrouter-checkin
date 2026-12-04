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

from checkin_app.infra.db import begin_immediate, session_factory as default_session_factory
from checkin_app.infra.models import NotificationOutboxModel, NotifyChannelModel
from checkin_app.notify._http import DeliveryError
from checkin_app.notify.feishu_app import FeishuAppSender
from checkin_app.notify.feishu_hook import FeishuWebhookSender
from checkin_app.notify.formatter import format_feishu_card, format_notification, should_notify
from checkin_app.notify.telegram import TelegramBot

_LOG = logging.getLogger(__name__)
_RETRY_MINUTES = (1, 5, 15, 60)
_MAX_CACHED_SENDERS = 64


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
        self._stopped = False

    def _due(self):
        return select(NotificationOutboxModel).where(
            NotificationOutboxModel.status == "pending",
            (NotificationOutboxModel.next_retry_at == None) | (NotificationOutboxModel.next_retry_at <= _utc(self.clock())),  # noqa: E711
        ).order_by(NotificationOutboxModel.id).limit(self.batch_size)

    def _expand(self) -> set[int]:
        """D-08: atomically assign/fan out each channel-less runner snapshot.

        [DECISION] reuse the source row for the first target, create one child
        per additional target in the same transaction. Never mutate payloads.
        Each target can then fail independently without resending successes.
        """
        with self.session_factory() as session:
            begin_immediate(session)
            now = _utc(self.clock())
            rows = session.exec(self._due()).all()
            channels = session.exec(select(NotifyChannelModel).where(NotifyChannelModel.enabled == True).order_by(NotifyChannelModel.id)).all()  # noqa: E712
            for row in rows:
                if row.channel_id is not None:
                    continue
                available = [c for c in channels if not row.channel_kind or c.kind == row.channel_kind]
                if not available:
                    row.status, row.last_error = "failed", "no_enabled_channel"
                    row.last_attempt_at = now
                else:
                    targets = [c for c in available if should_notify(row.payload, c.strategy)]
                    if not targets:
                        # [DECISION] the schema has only pending/sent/failed;
                        # machine-readable last_error distinguishes suppression.
                        row.status, row.last_error, row.sent_at = "sent", "policy_suppressed", now
                        row.last_attempt_at = now
                    else:
                        row.channel_id, row.channel_kind = targets[0].id, targets[0].kind
                        for channel in targets[1:]:
                            session.add(NotificationOutboxModel(
                                run_id=row.run_id, channel_id=channel.id, channel_kind=channel.kind,
                                payload=dict(row.payload), created_at=row.created_at,
                            ))
                session.add(row)
            session.commit()
            return {c.id for c in channels if c.id is not None}

    async def _evict_sender(self, channel_id: int) -> bool:
        cached = self._senders.pop(channel_id, None)
        if cached is None:
            return False
        try:
            await self._close_sender(cached[1])
        except Exception:
            _LOG.warning("通知客户端关闭失败")
        return True

    async def _prune_senders(self, *, valid_ids: set[int] | None = None) -> int:
        if not self._senders:
            return 0
        if valid_ids is None:
            with self.session_factory() as session:
                valid_ids = {
                    cid for cid in session.exec(
                        select(NotifyChannelModel.id).where(NotifyChannelModel.enabled == True)  # noqa: E712
                    ).all() if cid is not None
                }
        stale = [cid for cid in list(self._senders) if cid not in valid_ids]
        closed = 0
        for cid in stale:
            if await self._evict_sender(cid):
                closed += 1
        return closed

    async def _sender(self, channel: NotifyChannelModel):
        # A digest invalidates cached tokens/clients when encrypted settings or
        # public configuration change. No plaintext is used in cache keys/logs.
        fingerprint = hashlib.sha256((channel.secret_cipher or b"") + json.dumps(channel.config, sort_keys=True).encode() + channel.kind.encode()).hexdigest()
        cached = self._senders.get(channel.id)
        if cached and cached[0] == fingerprint:
            self._senders[channel.id] = self._senders.pop(channel.id)
            return cached[1]
        if cached:
            await self._evict_sender(channel.id)
        try:
            secrets = self.secret_box.decrypt(channel.secret_cipher) if channel.secret_cipher is not None and self.secret_box is not None else {}
        except Exception:
            raise DeliveryError("通知配置解密失败") from None
        sender = await self._build_sender(channel, secrets)
        while len(self._senders) >= _MAX_CACHED_SENDERS:
            oldest_id = next(iter(self._senders))
            await self._evict_sender(oldest_id)
        self._senders[channel.id] = (fingerprint, sender)
        return sender

    async def _build_sender(self, channel: NotifyChannelModel, secrets: dict, *, testing: bool = False):
        if self.sender_factory is not None:
            sender = self.sender_factory(channel, secrets)
            return await sender if inspect.isawaitable(sender) else sender

        def required(*names: str) -> str:
            value = next((secrets.get(name) for name in names if secrets.get(name)), None)
            if not isinstance(value, str):
                raise DeliveryError("通知密文配置不完整")
            return value

        options = {"transport": self.transport}
        if testing:
            options["retry_delays"] = ()
        if channel.kind in {"feishu_hook", "feishu_webhook", "feishu"}:
            return FeishuWebhookSender(required("webhook_url", "hook", "webhook"),
                                       secret=secrets.get("secret", secrets.get("sign_secret")), **options)
        if channel.kind == "feishu_app":
            app_id = channel.config.get("app_id") or secrets.get("app_id")
            if not isinstance(app_id, str) or not app_id:
                raise DeliveryError("飞书应用配置不完整")
            return FeishuAppSender(app_id, required("app_secret"),
                                   retry_authentication=not testing, **options)
        if channel.kind == "telegram":
            return TelegramBot(required("token", "bot_token"), proxy=secrets.get("proxy_url"), **options)
        raise DeliveryError("未知通知渠道类型")

    async def _deliver(self, channel: NotifyChannelModel, payload: dict, *, sender=None) -> None:
        sender = sender if sender is not None else await self._sender(channel)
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

    async def test_channel(self, channel_id: int) -> None:
        """Explicit one-shot test: no outbox/run writes and no automatic replay."""
        sender = None
        async with self._lock:
            if self._stopped:
                raise DeliveryError("通知服务正在停止，未发送测试通知。")
            try:
                with self.session_factory() as session:
                    channel = session.get(NotifyChannelModel, channel_id)
                if channel is None:
                    raise LookupError("Notification channel not found")
                secrets = self.secret_box.decrypt(channel.secret_cipher) if channel.secret_cipher is not None and self.secret_box is not None else {}
                sender = await self._build_sender(channel, secrets, testing=True)
                when = _utc(self.clock()).isoformat()
                await self._deliver(channel, {
                    "trigger": "test", "status": "success", "timezone": "Asia/Shanghai",
                    "finished_at": when, "masked_message": "这是渠道连通性测试，不执行签到，也不修改账号状态。",
                }, sender=sender)
            except LookupError:
                raise
            except Exception:
                raise DeliveryError("测试通知未确认送达；不会自动重试，请检查配置或目标会话。") from None
            finally:
                if sender is not None:
                    try:
                        await self._close_sender(sender)
                    except Exception:
                        _LOG.warning("通知测试客户端关闭失败")

    def _record(self, row_id: int, *, error: bool = False, suppressed: bool = False, terminal_error: str | None = None) -> None:
        with self.session_factory() as session:
            begin_immediate(session)
            row = session.get(NotificationOutboxModel, row_id)
            if row is None or row.status != "pending":
                return
            now = _utc(self.clock())
            row.last_attempt_at = now
            if terminal_error is not None:
                row.status = "failed"
                row.last_error = terminal_error
                row.next_retry_at = None
                row.channel_id = None
            elif error:
                row.retry_count += 1
                # [DECISION] four *retries* after the initial attempt use all
                # specified delays. A fifth failure is terminal (D-08).
                row.last_error = "delivery_failed"
                if row.retry_count <= len(_RETRY_MINUTES):
                    row.next_retry_at = now + timedelta(minutes=_RETRY_MINUTES[row.retry_count - 1])
                else:
                    row.status, row.next_retry_at = "failed", None
            else:
                row.status, row.sent_at, row.next_retry_at = "sent", now, None
                row.last_error = "policy_suppressed" if suppressed else None
            session.add(row)
            session.commit()

    async def tick(self) -> int:
        """Run a due batch; cancellation leaves pending rows recoverable."""
        async with self._lock:
            if self._stopped:
                return 0
            enabled_ids = self._expand()
            if self._senders:
                await self._prune_senders(valid_ids=enabled_ids)
            with self.session_factory() as session:
                rows = list(session.exec(self._due()).all())
            for row in rows:
                if self._stopped:
                    break
                try:
                    with self.session_factory() as session:
                        channel = session.get(NotifyChannelModel, row.channel_id)
                    if channel is None:
                        if row.channel_id is not None:
                            await self._evict_sender(row.channel_id)
                        self._record(row.id, terminal_error="channel_deleted")
                        continue
                    if not channel.enabled or not should_notify(row.payload, channel.strategy):
                        if not channel.enabled and channel.id is not None:
                            await self._evict_sender(channel.id)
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
        self._stopped = False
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
        self._stopped = True
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None
        tasks = [task for task in (self._task, self._event_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = self._event_task = None
        async with self._lock:
            cached = list(self._senders.values())
            self._senders.clear()
            for _, sender in cached:
                try:
                    await self._close_sender(sender)
                except Exception:
                    _LOG.warning("通知客户端关闭失败")
