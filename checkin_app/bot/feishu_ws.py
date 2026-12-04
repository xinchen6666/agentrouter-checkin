"""Feishu command adapter around lark-oapi 1.9.0's blocking WS lifecycle."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from checkin_app.bot.commands import dispatch_reply, router_lifecycle
from checkin_app.notify.feishu_app import FeishuAppSender, build_ws_client

_LOG = logging.getLogger(__name__)
_SDK_OWNER = threading.Lock()


class FeishuBotService:
    def __init__(self, app_id: str, app_secret: str, router: Any, *, sender=None,
                 ws_factory=build_ws_client) -> None:
        self._app_id, self._app_secret = app_id, app_secret
        self.router = router
        self.sender = sender or FeishuAppSender(app_id, app_secret)
        self._owns_sender = sender is None
        self.ws_factory = ws_factory
        self._client = None
        self._thread: threading.Thread | None = None
        self._sdk_loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        self._messages: set[asyncio.Task] = set()

    async def _on_message(self, open_id: str, chat_id: str, text: str, message_id: str) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._messages.add(task)
        try:
            if self._stopping:
                return
            async def reply(text):
                if not self._stopping:
                    await self.sender.send_text(chat_id=chat_id, text=text)
            await dispatch_reply(self.router, "feishu", open_id, chat_id, text, message_id, reply)
        except Exception:
            # A malformed command or failed reply never ends the SDK connection.
            _LOG.warning("飞书单条命令处理失败")
        finally:
            if task is not None:
                self._messages.discard(task)

    async def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        # [DECISION] 1.9.0 uses module-global `loop`, so only one SDK WS service
        # can own it in this single-instance application. Outbound senders do
        # not use the SDK and are unaffected.
        if not _SDK_OWNER.acquire(blocking=False):
            raise RuntimeError("飞书长连接已在运行")
        self._stopping = False
        await router_lifecycle(self.router, "start", "feishu")
        try:
            self._client = self.ws_factory(self._app_id, self._app_secret, self._on_message)
        except Exception:
            _SDK_OWNER.release()
            raise RuntimeError("飞书长连接初始化失败") from None
        application_loop = asyncio.get_running_loop()
        ready = application_loop.create_future()

        def resolve_ready():
            if not ready.done():
                ready.set_result(None)

        def worker():
            import lark_oapi.ws.client as sdk

            sdk_loop = asyncio.new_event_loop()
            previous_loop = sdk.loop
            try:
                asyncio.set_event_loop(sdk_loop)
                sdk.loop = self._sdk_loop = sdk_loop
                application_loop.call_soon_threadsafe(resolve_ready)
                # lark-oapi 1.9.0 calls requests during endpoint discovery and
                # run_until_complete in start(). Keep both off the app loop;
                # receive/reconnect/ping remain SDK-owned, not custom retries.
                self._client.start()
            except (asyncio.CancelledError, RuntimeError):
                if not self._stopping:
                    _LOG.warning("飞书长连接已退出")
            except Exception:
                _LOG.warning("飞书长连接启动失败")
            finally:
                pending = asyncio.all_tasks(sdk_loop)
                for task in pending:
                    task.cancel()
                if pending:
                    sdk_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                sdk_loop.run_until_complete(sdk_loop.shutdown_asyncgens())
                sdk_loop.close()
                sdk.loop = previous_loop
                self._sdk_loop = None
                _SDK_OWNER.release()

        self._thread = threading.Thread(target=worker, name="feishu-sdk-ws", daemon=True)
        try:
            self._thread.start()
        except Exception:
            _SDK_OWNER.release()
            raise RuntimeError("飞书长连接线程启动失败") from None
        await ready

    async def stop(self) -> None:
        self._stopping = True
        sdk_loop = self._sdk_loop
        if sdk_loop is not None and not sdk_loop.is_closed():
            async def shutdown():
                # 1.9.0 has no public stop(). Disable reconnection before closing
                # its socket, then cancel SDK-owned select/ping/receive tasks.
                self._client._auto_reconnect = False
                try:
                    await asyncio.wait_for(self._client._disconnect(), timeout=3)
                except Exception:
                    _LOG.warning("飞书长连接关闭失败")
                finally:
                    current = asyncio.current_task()
                    for task in asyncio.all_tasks():
                        if task is not current:
                            task.cancel()
            try:
                asyncio.run_coroutine_threadsafe(shutdown(), sdk_loop)
            except RuntimeError:
                pass  # SDK startup may have failed and closed its loop already.
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, 5)
            if self._thread.is_alive():
                # SDK bootstrap uses a synchronous requests call. A stalled
                # upstream can outlive this bounded stop; thread is a daemon.
                _LOG.warning("飞书 SDK 正在等待网络退出")
            else:
                self._thread = None
        messages = list(self._messages)
        for task in messages:
            task.cancel()
        await asyncio.gather(*messages, return_exceptions=True)
        await router_lifecycle(self.router, "stop", "feishu")
        if self._owns_sender:
            await self.sender.aclose()
