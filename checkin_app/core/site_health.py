"""Single-instance, read-only monitoring of the configured sites' public status."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import timedelta
from itertools import batched

import httpx
from sqlalchemy import or_
from sqlmodel import select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.scheduler import Clock, SessionFactory, as_utc
from checkin_app.core.services import _https_origin, validate_proxy_url
from checkin_app.infra.db import begin_immediate, run_db_job
from checkin_app.infra.models import SiteModel, utcnow
from checkin_app.infra.secrets import SecretBox
from checkin_app.infra.site_health import SiteHealthModel

_LOG = logging.getLogger(__name__)
_CONCURRENCY = 3
_COOLDOWN = timedelta(seconds=30)
_TIMEOUT = 10.0
_MAX_BYTES = 1024 * 1024


class SiteHealthService:
    def __init__(self, factory: SessionFactory, secret_box: SecretBox, *, enabled: bool = False,
                 interval_minutes: int = 30, clock: Clock = utcnow,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.factory, self.box, self.clock = factory, secret_box, clock
        self.enabled, self.interval = enabled, timedelta(minutes=interval_minutes)
        self.transport = transport
        self._slots = asyncio.Semaphore(_CONCURRENCY)
        self._inflight: dict[str, asyncio.Task] = {}
        self._task: asyncio.Task | None = None
        self._stopping = False

    def _view(self, record: SiteHealthModel) -> dict:
        # Lazy import: diagnostics itself imports WebSettings via the web package.
        from checkin_app.diagnostics import SITE_LEVEL

        checked = as_utc(record.checked_at)
        return {
            "status": record.status if record.status in SITE_LEVEL else "unexpected",
            "checked_at": checked, "latency_ms": record.latency_ms, "http_status": record.http_status,
            "quota_mismatch": record.quota_mismatch, "consecutive_failures": record.consecutive_failures,
            "last_success_at": as_utc(record.last_success_at) if record.last_success_at else None,
            "stale": not timedelta(0) <= as_utc(self.clock()) - checked < self.interval,
        }

    def list_results(self) -> dict[str, dict]:
        query = (select(SiteModel.key, SiteHealthModel).join(SiteHealthModel, SiteHealthModel.site_id == SiteModel.id)
                 .where(SiteModel.enabled.is_(True), SiteHealthModel.checked_at.is_not(None)))
        with self.factory() as session:
            return {key: self._view(record) for key, record in session.exec(query)}

    def _prepare(self, key: str, automatic: bool) -> tuple[SiteModel, str] | dict:
        # Reserve the generation before releasing SQLite. No DB connection or
        # write lock is held across HTTP; edits invalidate even a first probe.
        with self.factory() as session:
            begin_immediate(session)
            site = session.exec(select(SiteModel).where(SiteModel.key == key)).first()
            if site is None:
                raise LookupError("Site not found")
            if not site.enabled:
                raise SafeUserError("site_health_disabled")
            record = session.get(SiteHealthModel, site.id)
            if record is not None and record.checked_at:
                age = as_utc(self.clock()) - as_utc(record.checked_at)
                if timedelta(0) <= age < (self.interval if automatic else _COOLDOWN):
                    return self._view(record)
            session.expunge(site)
            if record is None:
                record = SiteHealthModel(site_id=site.id)
                session.add(record)
            generation = record.generation
            session.commit()
            return site, generation

    def _finish(self, site_id: int, generation: str, status: str, http_status: int | None,
                mismatch: bool, latency: int) -> dict:
        with self.factory() as session:
            begin_immediate(session)
            record = session.get(SiteHealthModel, site_id)
            if record is None or record.generation != generation:
                raise SafeUserError("site_health_changed")
            record.checked_at = as_utc(self.clock())
            record.status, record.http_status = status, http_status
            record.latency_ms, record.quota_mismatch = latency, mismatch
            if status == "ok":
                record.consecutive_failures = 0
                record.last_success_at = record.checked_at
            else:
                record.consecutive_failures += 1
            result = self._view(record)
            session.commit()
            return result

    async def _probe(self, site: SiteModel) -> tuple[str, int | None, bool]:
        from checkin_app.diagnostics import SiteProbe, _classify_response, _network_status

        try:
            origin = _https_origin(site.base_url)
            proxy = None
            if site.proxy_cipher is not None or site.proxy_url is not None:
                # The display URL is never an alternative route. A missing key,
                # bad ciphertext or empty decrypted proxy must fail closed.
                proxy = validate_proxy_url(self.box.decrypt(site.proxy_cipher)["proxy_url"])
                if not proxy:
                    return "network", None, False
            # Use the bare transport, not the login client: one fixed GET, no
            # redirects (even same-origin), cookies, challenge solving or retries.
            async with asyncio.timeout(_TIMEOUT):
                async with self.transport or httpx.AsyncHTTPTransport(proxy=proxy, trust_env=False) as transport:
                    request = httpx.Request("GET", origin + "/api/status",
                                            headers={"Accept": "application/json", "Accept-Encoding": "identity"})
                    response = await transport.handle_async_request(request)
                    try:
                        code = response.status_code
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            return "unexpected", code, False
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > _MAX_BYTES:
                                return "unexpected", code, False
                            data.extend(chunk)
                    finally:
                        await response.aclose()
            status, _, unit = _classify_response(code, data.decode("utf-8", errors="replace"))
            probe = SiteProbe(site.key, site.name, origin, status, "", quota_per_unit=unit,
                              configured_quota_per_unit=site.quota_per_unit)
            return status, code, probe.quota_unit_differs
        except (TimeoutError, httpx.TimeoutException):
            return "timeout", None, False
        except Exception as exc:
            return _network_status(exc), None, False

    async def _run_one(self, key: str, automatic: bool) -> dict:
        async with self._slots:
            prepared = await run_db_job(self.factory, self._prepare, key, automatic)
            if isinstance(prepared, dict):
                return prepared
            site, generation = prepared
            start = time.monotonic()
            status, code, mismatch = await self._probe(site)
            latency = max(0, round((time.monotonic() - start) * 1000))
            return await run_db_job(self.factory, self._finish, site.id, generation, status, code, mismatch, latency)

    async def check(self, site_key: str) -> dict:
        return await self._check(site_key, automatic=False)

    async def _check(self, key: str, *, automatic: bool) -> dict:
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", key):
            raise LookupError("Site not found")
        if self._stopping:
            raise SafeUserError("site_health_disabled")
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._run_one(key, automatic), name="site-health-check")
            self._inflight[key] = task

            def settled(done: asyncio.Task) -> None:
                self._inflight.pop(key, None)
                if not done.cancelled():
                    done.exception()  # The last HTTP observer may have disconnected.

            task.add_done_callback(settled)
        return await asyncio.shield(task)

    def _due(self) -> list[str]:
        now = as_utc(self.clock())
        last = SiteHealthModel.checked_at
        query = (select(SiteModel.key).outerjoin(SiteHealthModel, SiteHealthModel.site_id == SiteModel.id)
                 .where(SiteModel.enabled.is_(True), or_(last.is_(None), last <= now - self.interval, last > now))
                 .order_by(SiteModel.id))
        with self.factory() as session:
            return list(session.exec(query))

    async def tick(self) -> None:
        if not self.enabled or self._stopping:
            return

        async def automatic(key: str) -> None:
            try:
                await self._check(key, automatic=True)
            except (LookupError, SafeUserError):
                pass  # Deleted, reconfigured or disabled since the due query.
            except Exception:
                _LOG.warning("Site health check unavailable")

        for keys in batched(await run_db_job(self.factory, self._due), _CONCURRENCY):
            await asyncio.gather(*(automatic(key) for key in keys))

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                _LOG.warning("Site health scheduling unavailable")
            await asyncio.sleep(30)

    async def start(self) -> None:
        if self.enabled and not self._stopping and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="site-health-monitor")

    async def stop(self) -> None:
        self._stopping = True
        tasks = list(self._inflight.values())
        if self._task is not None:
            tasks.append(self._task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
