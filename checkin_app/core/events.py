"""Bounded in-process events for SSE and notification wakeups (D-08).

The database outbox remains authoritative; events are disposable hints. A slow
subscriber drops its oldest event by default and never delays a check-in.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

EVENT_TYPES = frozenset({"checkin_started", "checkin_finished", "account_status_changed"})


@dataclass(frozen=True)
class Event:
    """D-08: an event contains only a public result, never credentials."""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: int = 0

    @property
    def data(self) -> dict[str, Any]:
        return self.payload

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "type": self.type, "payload": self.payload, "created_at": self.created_at.isoformat()}


class EventSubscription(AsyncIterator[Event]):
    """Use ``async with bus.subscribe() as events: async for event in events``."""

    def __init__(self, bus: AsyncEventBus, types: frozenset[str], maxsize: int) -> None:
        self.bus = bus
        self.types = types
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0
        self.closed = False

    async def __aenter__(self) -> EventSubscription:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.close()

    def __aiter__(self) -> EventSubscription:
        return self

    async def __anext__(self) -> Event:
        return await self.get()

    async def get(self) -> Event:
        if self.closed and self.queue.empty():
            raise StopAsyncIteration
        item = await self.queue.get()
        self.queue.task_done()
        if item is None:
            raise StopAsyncIteration
        return item

    def close(self) -> None:
        self.bus.unsubscribe(self)


class AsyncEventBus:
    """D-08: bounded, non-blocking fanout; lost events are recovered from DB.

    [DECISION] ``drop_oldest`` favours the latest UI state. Consumers requiring
    every notification must read NotificationOutboxModel rather than this queue.
    """

    def __init__(
        self,
        max_queue_size: int = 100,
        *,
        slow_consumer: Literal["drop_oldest", "drop_newest"] = "drop_oldest",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if max_queue_size < 1 or slow_consumer not in {"drop_oldest", "drop_newest"}:
            raise ValueError("Invalid event buffer settings")
        self.max_queue_size = max_queue_size
        self.slow_consumer = slow_consumer
        self.clock = clock or (lambda: datetime.now(UTC))
        self._subscriptions: set[EventSubscription] = set()
        self._sequence = 0
        self._closed = False

    @property
    def subscriber_count(self) -> int:
        return len(self._subscriptions)

    def subscribe(self, event_types: str | Iterable[str] | None = None, *, maxsize: int | None = None) -> EventSubscription:
        if self._closed:
            raise RuntimeError("Event bus is closed")
        selected = frozenset({event_types} if isinstance(event_types, str) else event_types or EVENT_TYPES)
        if not selected <= EVENT_TYPES:
            raise ValueError("Unknown event type")
        capacity = self.max_queue_size if maxsize is None else maxsize
        if capacity < 1:
            raise ValueError("Event queue must be bounded and nonempty")
        subscription = EventSubscription(self, selected, capacity)
        self._subscriptions.add(subscription)
        return subscription

    def unsubscribe(self, subscription: EventSubscription) -> None:
        self._subscriptions.discard(subscription)
        if subscription.closed:
            return
        subscription.closed = True
        # Wake a blocked iterator even when its buffer was full.
        while not subscription.queue.empty():
            subscription.queue.get_nowait()
            subscription.queue.task_done()
        subscription.queue.put_nowait(None)

    async def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> Event:
        if event_type not in EVENT_TYPES:
            raise ValueError("Unknown event type")
        self._sequence += 1
        event = Event(event_type, dict(payload or {}), self.clock(), self._sequence)
        if self._closed:
            return event
        for subscription in tuple(self._subscriptions):
            if event_type not in subscription.types:
                continue
            if subscription.queue.full():
                subscription.dropped += 1
                if self.slow_consumer == "drop_newest":
                    continue
                subscription.queue.get_nowait()
                subscription.queue.task_done()
            # There are no await points in the fanout; subscribers cannot race it.
            subscription.queue.put_nowait(event)
        return event

    async def close(self) -> None:
        self._closed = True
        for subscription in tuple(self._subscriptions):
            self.unsubscribe(subscription)
