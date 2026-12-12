"""D-08: DB outbox is authoritative; events only accelerate delivery.

Single-process deployment follows FINAL_PLAN. No runner or check-in service is
imported here. Only the two outboxes own retry state, never account runs.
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

from checkin_app.core import digests
from checkin_app.infra.db import begin_immediate, run_db_job, session_factory as default_session_factory
from checkin_app.infra.models import DailyDigestModel, NotificationOutboxModel, NotifyChannelModel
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

    def _due(self, model=NotificationOutboxModel):
        return select(model).where(
            model.status == "pending",
            (model.next_retry_at.is_(None)) | (model.next_retry_at <= _utc(self.clock())),
        ).order_by(model.id).limit(self.batch_size)

    @staticmethod
    def _individual(channel, payload) -> bool:
        return (channel.config.get("daily_mode", "off") in ("off", "extra")
                and should_notify(payload, channel.strategy))

    def _expand(self) -> dict[int, dict]:
        """D-08: atomically assign/fan out each channel-less runner snapshot.

        [DECISION] reuse the source row for the first target, create one child
        per additional target in the same transaction. Never mutate payloads.
        Each target can then fail independently without resending successes.
        """
        with self.session_factory() as session:
            begin_immediate(session)
            now = _utc(self.clock())
            rows = session.exec(self._due()).all()
            channel = NotifyChannelModel
            channels = session.exec(select(channel.id, channel.kind, channel.strategy, channel.config)
                                    .where(channel.enabled.is_(True)).order_by(channel.id)).all()
            for row in rows:
                if row.channel_id is not None:
                    continue
                available = [c for c in channels if not row.channel_kind or c.kind == row.channel_kind]
                if not available:
                    row.status, row.last_error = "failed", "no_enabled_channel"
                    row.last_attempt_at = now
                else:
                    targets = [c for c in available if self._individual(c, row.payload)]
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
            configs = {c.id: c.config for c in channels if c.id is not None}
            session.commit()
            return configs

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

    def _record(self, receipt: NotificationOutboxModel | DailyDigestModel, *, error: bool = False,
                suppressed: bool = False, terminal_error: str | None = None) -> None:
        with self.session_factory() as session:
            begin_immediate(session)
            row = session.get(type(receipt), receipt.id)
            if row is None or row.status != "pending":
                return
            now = _utc(self.clock())
            row.last_attempt_at = now
            if terminal_error is not None:
                row.status = "failed"
                row.last_error = terminal_error
                row.next_retry_at = None
                if terminal_error == "channel_deleted":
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

    async def _send_pending(self, model) -> int:
        with self.session_factory() as session:
            # Unassigned per-run rows still need fan-out, not a deletion error.
            rows = session.exec(self._due(model).where(model.channel_id.is_not(None))).all()
        for row in rows:
            if self._stopped:
                break
            try:
                with self.session_factory() as session:
                    # An earlier send may have awaited HTTP while a channel was
                    # deleted and its numeric ID reused. Check the *receipt's*
                    # current assignment and state, not just the cached ID.
                    channel = session.exec(select(NotifyChannelModel).join(model).where(
                        model.id == row.id, model.channel_id == row.channel_id, model.status == "pending")).first()
                if channel is None:
                    await self._evict_sender(row.channel_id)
                    self._record(row, terminal_error="channel_deleted")
                    continue
                if model is DailyDigestModel:
                    if row.report_day != _utc(self.clock()).astimezone(digests.REPORT_ZONE).date().isoformat():
                        self._record(row, terminal_error="digest_expired")
                        continue
                    allowed = digests.enabled(channel.config)
                else:
                    allowed = self._individual(channel, row.payload)
                if not channel.enabled or not allowed:
                    if not channel.enabled:
                        await self._evict_sender(channel.id)
                    self._record(row, suppressed=True)
                    continue
                await self._deliver(channel, row.payload)
            except Exception:
                # Never persist arbitrary third-party exception messages.
                _LOG.warning("通知发送失败；仅重试通知 (%s id=%s)", model.__tablename__, row.id)
                self._record(row, error=True)
            else:
                self._record(row)
        return len(rows)

    async def tick(self) -> int:
        """Run a due batch; cancellation leaves pending rows recoverable."""
        async with self._lock:
            if self._stopped:
                return 0
            configs = self._expand()
            if self._senders:
                await self._prune_senders(valid_ids=set(configs))
            count = 0
            if any(map(digests.enabled, configs.values())):
                try:
                    now = _utc(self.clock())
                    with self.session_factory() as session:
                        missing = digests.missing_targets(session, configs, now)
                    if missing:
                        await run_db_job(self.session_factory, digests.enqueue, self.session_factory, now, missing)
                except Exception:
                    _LOG.warning("生成每日汇总失败，等待下一轮")
                try:
                    count = await self._send_pending(DailyDigestModel)
                except Exception:
                    _LOG.warning("日报队列暂时不可用，继续处理单条通知")
            return count + await self._send_pending(NotificationOutboxModel)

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
