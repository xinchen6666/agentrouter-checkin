"""Native Telegram long-poll command adapter with bounded network backoff."""

from __future__ import annotations

import asyncio
import logging
import hashlib

from sqlalchemy.dialects.sqlite import insert
from checkin_app.infra.models import AppSettingModel
from typing import Any

from checkin_app.bot.commands import dispatch_reply, router_lifecycle
from checkin_app.notify.telegram import TelegramBot

_LOG = logging.getLogger(__name__)


class TelegramPollService:
    def __init__(self, bot: TelegramBot | str, router: Any, *, sleep=asyncio.sleep,
                 poll_timeout: int = 30, transport=None, proxy: str | None = None) -> None:
        self._owns_bot = isinstance(bot, str)
        self.bot = TelegramBot(bot, transport=transport, proxy=proxy) if self._owns_bot else bot
        self.router, self.sleep, self.poll_timeout = router, sleep, poll_timeout
        self.session_factory = getattr(router, "session_factory", None)
        suffix = hashlib.sha256(bot.encode()).hexdigest()[:16] if isinstance(bot, str) else "default"
        self.offset_key = "telegram_offset:" + suffix
        self.offset: int | None = None
        if self.session_factory is not None:
            with self.session_factory() as session:
                saved = session.get(AppSettingModel, self.offset_key)
                self.offset = saved.value if saved and isinstance(saved.value, int) else None
        self._task: asyncio.Task | None = None
        self._stopping = False

    async def _on_message(self, chat_id, user_id, text, message_id) -> None:
        try:
            if self._stopping:
                return
            async def reply(text):
                if not self._stopping:
                    await self.bot.sendMessage(chat_id, text)
            await dispatch_reply(self.router, "telegram", str(user_id), str(chat_id), text, message_id, reply)
        except Exception:
            _LOG.warning("Telegram 单条命令处理失败")

    async def _run(self) -> None:
        failures = 0
        while True:
            try:
                updates = await self.bot.getUpdates(offset=self.offset, timeout=self.poll_timeout)
                for update in updates:
                    update_id = update.get("update_id")
                    if not isinstance(update_id, int) or (self.offset is not None and update_id < self.offset):
                        continue
                    # Advance even on malformed commands; one broken message
                    # must not poison the queue. Router additionally dedups IDs.
                    await TelegramBot.dispatch_update(update, self._on_message)
                    self.offset = update_id + 1
                    if self.session_factory is not None:
                        with self.session_factory() as session:
                            session.exec(insert(AppSettingModel).values(key=self.offset_key, value=self.offset)
                                         .on_conflict_do_update(index_elements=["key"], set_={"value": self.offset}))
                            session.commit()
                failures = 0
                # [DECISION] empty immediate responses/proxy failures must not
                # create a CPU loop; real long polls normally wait server-side.
                if not updates:
                    await self.sleep(0.25)
            except Exception:
                failures += 1
                _LOG.warning("Telegram 轮询失败，稍后重试")
                await self.sleep(min(60, 2 ** min(failures - 1, 6)))

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        await router_lifecycle(self.router, "start", "telegram")
        self._task = asyncio.create_task(self._run(), name="telegram-bot-poll")
        await asyncio.sleep(0)

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await router_lifecycle(self.router, "stop", "telegram")
        if self._owns_bot:
            await self.bot.aclose()
