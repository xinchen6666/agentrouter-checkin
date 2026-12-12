"""Health checks never use a real network, deployment database or account."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import Session, select

from checkin_app.core import site_health
from checkin_app.core.errors import SafeUserError
from checkin_app.core.services import SiteService
from checkin_app.core.site_health import SiteHealthService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.secrets import SecretBox
from checkin_app.infra.site_health import SiteHealthModel
from checkin_app.web.runtime import WebServices, build_runtime
from checkin_app.web.settings import WebSettings

CUSTOM = dict(key="sample", name="Sample", kind="newapi", base_url="https://sample.example")
NOW = datetime(2026, 7, 1, 2, 3, tzinfo=UTC)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    blocked = Mock(side_effect=AssertionError("Unexpected outbound transport"))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", blocked)
    yield
    blocked.assert_not_called()


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "test.db"))
    box = SecretBox(tmp_path / "key")
    state = SimpleNamespace(now=NOW, engine=engine, box=box)
    factory = lambda: Session(engine)
    state.sites = SiteService(factory, box, clock=lambda: state.now)
    state.service = lambda handler, **kw: SiteHealthService(factory, box, clock=lambda: state.now,
                                                           transport=httpx.MockTransport(handler), **kw)
    try:
        yield state
    finally:
        engine.dispose()


def test_settings_and_webservices_compatibility(monkeypatch):
    assert WebServices(None, None, None, None).site_health is None
    defaults = WebSettings(_env_file=None)
    assert not defaults.site_health_enabled and defaults.site_health_interval_minutes == 30
    monkeypatch.setenv("SITE_HEALTH_ENABLED", "true")
    for minutes in ("5", "1440"):
        monkeypatch.setenv("SITE_HEALTH_INTERVAL_MINUTES", minutes)
        config = WebSettings(_env_file=None)
        assert config.site_health_enabled and config.site_health_interval_minutes == int(minutes)
    for invalid in ("4", "1441", "-1", "5.5", "no"):
        with pytest.raises(ValidationError):
            WebSettings(_env_file=None, SITE_HEALTH_INTERVAL_MINUTES=invalid)


@pytest.mark.parametrize("status,body,expected", [
    (200, '{"data":{"system_name":"secret-response", "quota_per_unit":123}}', "ok"),
    (200, '<script>var arg1="a"</script><noscript>acw_sc__v2</noscript>', "waf_challenge"),
    (200, "secret-response", "unexpected"), (302, "", "unexpected"),
    (401, "", "forbidden"), (403, "", "forbidden"), (429, "", "rate_limited"),
    (502, "", "upstream_error"),
])
async def test_one_public_get_safe_snapshot_and_single_query(env, caplog, status, body, expected):
    calls, sql = [], []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, text=body, headers={"location": "https://external.example/login",
                                                          "set-cookie": "private-cookie=value"})

    event.listen(env.engine, "before_cursor_execute", lambda conn, cursor, stmt, *a: sql.append(stmt.lower()))
    service = env.service(handler)
    result = await service.check("agentrouter")
    request, = calls
    assert request.method == "GET" and str(request.url) == "https://ps.air-outer.com/api/status"
    assert not request.content and {"authorization", "cookie", "new-api-user"}.isdisjoint(request.headers)
    assert result == {
        "checked_at": NOW, "last_success_at": NOW if expected == "ok" else None,
        "latency_ms": result["latency_ms"], "status": expected, "http_status": status,
        "consecutive_failures": int(expected != "ok"), "quota_mismatch": expected == "ok", "stale": False,
    }
    assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
    assert not any(any(word in stmt for word in ("accounts", "run_logs", "outbox", "batch_")) for stmt in sql)
    sql.clear()
    assert service.list_results() == {"agentrouter": result}
    query, = sql
    assert query.startswith("select") and "proxy" not in query and "cipher" not in query
    with Session(env.engine) as session:
        raw = session.exec(select(SiteHealthModel)).one().model_dump()
    for sensitive in ("secret-response", "private-cookie", "external.example", "ps.air-outer.com"):
        assert sensitive not in str((result, raw, caplog.text))


@pytest.mark.parametrize("exc,expected", [
    (httpx.ConnectError("private-host"), "network"), (httpx.ReadTimeout("private-host"), "timeout"),
    (httpx.ConnectError("certificate verification failed private-host"), "tls_error"),
])
async def test_error_classification_does_not_store_or_log_exception(env, caplog, exc, expected):
    service = env.service(Mock(side_effect=exc))
    result = await service.check("anyrouter")
    assert result["status"] == expected and result["http_status"] is None
    with Session(env.engine) as session:
        raw = session.exec(select(SiteHealthModel)).one()
    assert "private-host" not in str((raw, result, caplog.text))


async def test_timeout_applies_to_whole_exchange_and_closes_stream(env, monkeypatch):
    closed = asyncio.Event()

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    monkeypatch.setattr(site_health, "_TIMEOUT", 0.05)
    service = env.service(lambda request: httpx.Response(200, stream=Slow()))
    result = await asyncio.wait_for(service.check("anyrouter"), 2)
    assert result["status"] == "timeout" and closed.is_set()


async def test_overlarge_response_is_not_buffered_or_fully_read(env, monkeypatch):
    chunks = []

    class Long(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(100):
                chunks.append(i)
                yield b"x" * 50

    monkeypatch.setattr(site_health, "_MAX_BYTES", 90)
    service = env.service(lambda request: httpx.Response(200, stream=Long()))
    assert (await service.check("anyrouter"))["status"] == "unexpected"
    assert chunks == [0, 1]


async def test_encrypted_proxy_is_used_and_broken_proxy_never_falls_back(env, monkeypatch, caplog):
    configured = "http://dummy:private-pass@proxy.example:8000"
    env.sites.update_site_runtime("anyrouter", proxy_url=configured)
    handler = Mock(return_value=httpx.Response(200, json={}))
    factory = Mock(return_value=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    service = SiteHealthService(lambda: Session(env.engine), env.box)
    assert (await service.check("anyrouter"))["status"] == "ok"
    factory.assert_called_once_with(proxy=configured, trust_env=False)
    for invalid in (b"bad-cipher", env.box.encrypt({"proxy_url": ""}), None):
        with env.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE sites SET proxy_cipher=? WHERE key='anyrouter'", (invalid,))
        assert not service.list_results()
        result = await service.check("anyrouter")
        assert result["status"] == "network" and result["consecutive_failures"] == 1
        assert "private-pass" not in str((result, caplog.text))
    handler.assert_called_once()
    assert "private-pass" not in str(handler.call_args)


async def test_manual_cooldown_interval_clock_and_failure_streak_survive_restart(env):
    env.sites.update_site_runtime("agentrouter", enabled=False)
    handler = Mock(side_effect=[httpx.Response(code, json={}) for code in (200, 429, 500, 200)])
    service = env.service(handler, enabled=True, interval_minutes=5)
    await service.tick()
    first = service.list_results()["anyrouter"]
    assert first["last_success_at"] == NOW and handler.call_count == 1
    env.now += timedelta(seconds=29)
    restart = env.service(handler, enabled=True, interval_minutes=5)
    assert await restart.check("anyrouter") == first
    env.now += timedelta(seconds=1)
    second = await restart.check("anyrouter")
    assert second["consecutive_failures"] == 1 and second["last_success_at"] == NOW
    env.now += timedelta(seconds=299)
    await restart.tick()
    assert handler.call_count == 2 and not restart.list_results()["anyrouter"]["stale"]
    env.now += timedelta(seconds=1)
    assert restart.list_results()["anyrouter"]["stale"]
    await restart.tick()
    assert restart.list_results()["anyrouter"]["consecutive_failures"] == 2
    env.now += timedelta(minutes=5)
    await restart.tick()
    last = restart.list_results()["anyrouter"]
    assert last["last_success_at"] == env.now and last["consecutive_failures"] == 0
    assert handler.call_count == 4


async def test_future_observation_is_stale_and_rechecked_after_clock_rollback(env):
    env.sites.update_site_runtime('agentrouter', enabled=False)
    handler = Mock(side_effect=lambda request: httpx.Response(200, json={}))
    service = env.service(handler, enabled=True)
    await service.check('anyrouter')
    env.now -= timedelta(hours=1)
    assert service.list_results()['anyrouter']['stale']
    await service.tick()
    current = service.list_results()['anyrouter']
    assert current['checked_at'] == env.now and not current['stale'] and handler.call_count == 2


async def test_disabled_missing_or_raw_url_are_not_probed(env):
    handler = Mock(return_value=httpx.Response(200, json={}))
    service = env.service(handler, enabled=True)
    for key in ("agentrouter", "anyrouter"):
        env.sites.update_site_runtime(key, enabled=False)
        with pytest.raises(SafeUserError, match="site_health_disabled"):
            await service.check(key)
    for key in ("missing", "https://sample.example", "anyrouter/other", ""):
        with pytest.raises(LookupError):
            await service.check(key)
    await service.tick()
    handler.assert_not_called()
    assert not service.list_results()


@pytest.mark.parametrize("mutation", ["disable", "origin", "delete-recreate"])
async def test_inflight_change_discards_result_even_with_frozen_clock_and_reused_id(env, mutation):
    started, released = asyncio.Event(), asyncio.Event()

    async def handler(request):
        started.set()
        await released.wait()
        return httpx.Response(500)

    original = env.sites.upsert_custom_site(CUSTOM)
    service = env.service(handler)
    task = asyncio.create_task(service.check("sample"))
    await asyncio.wait_for(started.wait(), 2)
    assert service.list_results() == {}
    if mutation == "disable":
        env.sites.update_site_runtime("sample", enabled=False)
    elif mutation == "origin":
        env.sites.upsert_custom_site(key="sample", base_url="https://other.example")
    else:
        env.sites.delete_custom_site("sample")
        assert env.sites.upsert_custom_site(CUSTOM)["id"] == original["id"]
        # New generation may finish first, but the old check cannot overwrite it.
        replacement = env.service(lambda request: httpx.Response(200, json={}))
        await replacement.check("sample")
    released.set()
    with pytest.raises(SafeUserError, match="site_health_changed"):
        await task
    if mutation == "delete-recreate":
        assert service.list_results()["sample"]["status"] == "ok"
        env.sites.delete_custom_site("sample")
    with Session(env.engine) as session:
        assert not session.exec(select(SiteHealthModel)).all()


async def test_background_and_manual_share_slots_and_single_flight(env):
    for i in range(5):
        env.sites.upsert_custom_site({**CUSTOM, "key": f"test{i}", "base_url": f"https://test{i}.example"})
    barrier, release = asyncio.Event(), asyncio.Event()
    calls = []
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        calls.append(request.url.host)
        active += 1
        peak = max(peak, active)
        if active == 3:
            barrier.set()
        await release.wait()
        active -= 1
        return httpx.Response(200, json={})

    service = env.service(handler, enabled=True)
    tick = asyncio.create_task(service.tick())
    await asyncio.wait_for(barrier.wait(), 3)
    observers = [asyncio.create_task(service.check("agentrouter")) for _ in range(5)]
    extra = asyncio.create_task(service.check("test4"))
    await asyncio.sleep(0)
    observers[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await observers[0]
    release.set()
    await asyncio.gather(tick, extra, *observers[1:])
    assert peak == 3 and len(calls) == len(set(calls)) == len(service.list_results()) == 7


def runtime_settings(tmp_path, **kwargs):
    return WebSettings(_env_file=None, db_url=f"sqlite:///{tmp_path}/runtime.db",
                       secret_key_path=tmp_path / "runtime.key", **kwargs)


@pytest.mark.parametrize("master,automatic", [(False, False), (True, False), (False, True), (True, True)])
async def test_runtime_double_gate_single_loop_and_stop_drains_manual_too(tmp_path, master, automatic):
    runtime = build_runtime(runtime_settings(tmp_path, background_tasks_enabled=master, site_health_enabled=automatic))
    service = runtime.services.site_health
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def block(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    service.transport = httpx.MockTransport(block)
    if master:
        await runtime.start()
    assert (service._task is not None) == (master and automatic)
    task = service._task
    await service.start()
    assert service._task is task
    manual = asyncio.create_task(service.check("agentrouter"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        await asyncio.wait_for(runtime.stop(), 3)
    with pytest.raises(asyncio.CancelledError):
        await manual
    assert cancelled.is_set() and not service._inflight and (task is None or task.done())


async def test_startup_preserves_seed_and_unchanged_encrypted_custom_snapshot(tmp_path):
    settings = runtime_settings(tmp_path, site_health_enabled=True,
                                sites_json=json.dumps([{**CUSTOM, "proxy_url": "http://user:fake@proxy.example"}]))
    calls = Mock(side_effect=lambda request: httpx.Response(200, json={}))
    for _ in range(2):
        runtime = build_runtime(settings)
        try:
            service = runtime.services.site_health
            service.transport = httpx.MockTransport(calls)
            await service.tick()
            assert set(service.list_results()) == {"agentrouter", "anyrouter", "sample"}
        finally:
            await runtime.stop()
    assert calls.call_count == 3


async def test_legacy_upgrade_installs_model_trigger_and_cascade_idempotently(env):
    with env.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER invalidate_site_health")
        conn.exec_driver_sql("DROP TABLE site_health")
    init_db(env.engine, env.box)
    init_db(env.engine, env.box)
    env.sites.upsert_custom_site(CUSTOM)
    service = env.service(lambda request: httpx.Response(200, json={}))
    await service.check("sample")
    assert "sample" in service.list_results()
    env.sites.upsert_custom_site(key="sample", quota_per_unit=100)
    assert not service.list_results()
    await service.check("sample")
    env.sites.delete_custom_site("sample")
    with Session(env.engine) as session:
        assert not session.exec(select(SiteHealthModel)).all()
