"""Offline regressions for Node permission probe cache and bounded ChallengeCache."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from checkin_app.providers.waf import acw
from checkin_app.providers.waf.acw import ChallengeCache


def _make_fake_node(path: Path, content: bytes = b"#!/bin/sh\n") -> Path:
    path.write_bytes(content)
    return path


async def test_node_permission_cache_hits_and_caches_empty_node18_result(tmp_path, monkeypatch):
    fake_node = _make_fake_node(tmp_path / "node18", b"node18-bin")
    calls = []

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        if "--help" in args:
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"Node.js v18\n  --no-addons\n", b"")))
        payload = json.dumps([acw.COOKIE_NAME + "=abcdef0123456789"]).encode()
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(payload, b"")))

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    first = await acw.solve_via_node("<script>1</script>", node_path=str(fake_node))
    second = await acw.solve_via_node("<script>2</script>", node_path=str(fake_node))
    assert first == ("abcdef0123456789", "node")
    assert second == ("abcdef0123456789", "node")
    help_calls = [entry for entry in calls if "--help" in entry[0]]
    solver_calls = [entry for entry in calls if "--help" not in entry[0]]
    assert len(help_calls) == 1
    assert len(solver_calls) == 2
    assert help_calls[0][1]["env"] == {}
    assert help_calls[0][1]["preexec_fn"] is acw._node_limits
    assert help_calls[0][1]["stderr"] == asyncio.subprocess.DEVNULL
    assert "checkin-waf-" in help_calls[0][1]["cwd"]
    for args, _ in solver_calls:
        assert "--permission" not in args and "--experimental-permission" not in args


async def test_node_permission_cache_coalesces_concurrent_probes(tmp_path, monkeypatch):
    fake_node = _make_fake_node(tmp_path / "node22", b"node22-bin")
    started = asyncio.Event()
    release = asyncio.Event()
    help_count = 0

    async def spawn(*args, **kwargs):
        nonlocal help_count
        if "--help" in args:
            help_count += 1
            started.set()
            async def communicate():
                await release.wait()
                return (b"Node.js v22\n  --permission  enable permission model\n", b"")
            return SimpleNamespace(returncode=0, communicate=communicate, kill=Mock())
        payload = json.dumps([acw.COOKIE_NAME + "=abcdef0123456789"]).encode()
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(payload, b"")))

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    tasks = [asyncio.create_task(acw._node_permission_flags(str(fake_node))) for _ in range(8)]
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0)
    assert help_count == 1
    release.set()
    results = await asyncio.gather(*tasks)
    assert results == [("--permission",)] * 8
    assert help_count == 1
    # Subsequent call hits cache without another probe.
    assert await acw._node_permission_flags(str(fake_node)) == ("--permission",)
    assert help_count == 1


async def test_node_permission_cache_does_not_cache_failure_timeout_or_cancel(tmp_path, monkeypatch):
    fake_node = _make_fake_node(tmp_path / "node-flaky", b"node-flaky")
    attempts = 0
    killed = []

    async def spawn(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", b"")))
        if attempts == 2:
            kill = Mock(side_effect=lambda: killed.append("timeout"))
            return SimpleNamespace(
                returncode=None,
                communicate=AsyncMock(side_effect=[asyncio.TimeoutError(), (b"", b"")]),
                kill=kill,
            )
        if attempts == 3:
            kill = Mock(side_effect=lambda: killed.append("cancel"))
            return SimpleNamespace(
                returncode=None,
                communicate=AsyncMock(side_effect=[asyncio.CancelledError(), (b"", b"")]),
                kill=kill,
            )
        return SimpleNamespace(
            returncode=0,
            communicate=AsyncMock(return_value=(b"Node.js v20\n  --experimental-permission\n", b"")),
            kill=Mock(),
        )

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    with pytest.raises(RuntimeError):
        await acw._node_permission_flags(str(fake_node))
    with pytest.raises(asyncio.TimeoutError):
        await acw._node_permission_flags(str(fake_node))
    with pytest.raises(asyncio.CancelledError):
        await acw._node_permission_flags(str(fake_node))
    assert killed == ["timeout", "cancel"]
    # Fourth attempt succeeds and is cached.
    assert await acw._node_permission_flags(str(fake_node)) == ("--experimental-permission",)
    assert await acw._node_permission_flags(str(fake_node)) == ("--experimental-permission",)
    assert attempts == 4


async def test_node_permission_concurrent_partial_cancel_keeps_shared_probe_alive(tmp_path, monkeypatch):
    fake_node = _make_fake_node(tmp_path / "node-cancel", b"node-cancel")
    started = asyncio.Event()
    release = asyncio.Event()
    kill_mock = Mock()
    help_count = 0

    async def spawn(*args, **kwargs):
        nonlocal help_count
        help_count += 1
        started.set()
        async def communicate():
            await release.wait()
            return (b"Node.js v22\n  --permission\n", b"")
        return SimpleNamespace(returncode=0, communicate=communicate, kill=kill_mock)

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    first = asyncio.create_task(acw._node_permission_flags(str(fake_node)))
    second = asyncio.create_task(acw._node_permission_flags(str(fake_node)))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    kill_mock.assert_not_called()
    release.set()
    assert await second == ("--permission",)
    assert help_count == 1
    assert await acw._node_permission_flags(str(fake_node)) == ("--permission",)
    assert help_count == 1


async def test_node_permission_all_waiters_cancelled_kills_probe_and_does_not_cache(tmp_path, monkeypatch):
    fake_node = _make_fake_node(tmp_path / "node-cancel-all", b"node-cancel-all")
    started = asyncio.Event()
    kill_mock = Mock()
    reaped = asyncio.Event()
    help_count = 0

    async def spawn(*args, **kwargs):
        nonlocal help_count
        help_count += 1
        if help_count == 1:
            started.set()
            async def communicate():
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    raise
            async def communicate_wrapper():
                if kill_mock.called:
                    reaped.set()
                    return (b"", b"")
                return await communicate()
            return SimpleNamespace(returncode=None, communicate=communicate_wrapper, kill=kill_mock)
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"Node v18\n", b"")), kill=Mock())

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    first = asyncio.create_task(acw._node_permission_flags(str(fake_node)))
    second = asyncio.create_task(acw._node_permission_flags(str(fake_node)))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0)
    first.cancel()
    second.cancel()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    kill_mock.assert_called_once()
    assert reaped.is_set()
    assert await acw._node_permission_flags(str(fake_node)) == ()
    assert help_count == 2


async def test_node_permission_cache_invalidates_on_size_mtime_and_realpath_change(tmp_path, monkeypatch):
    bin_v1 = _make_fake_node(tmp_path / "node-v1", b"version-1")
    bin_v2 = _make_fake_node(tmp_path / "node-v2", b"version-2-other")
    link = tmp_path / "node-link"
    link.symlink_to(bin_v1)

    outputs = [
        b"Node v18\n",
        b"Node v20\n  --experimental-permission\n",
        b"Node v22\n  --permission\n",
        b"Node v22\n  --permission\n",
    ]
    calls = 0

    async def spawn(*args, **kwargs):
        nonlocal calls
        out = outputs[calls]
        calls += 1
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(out, b"")))

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    # 1. Initial probe via symlink -> v18 ()
    assert await acw._node_permission_flags(str(link)) == ()
    assert await acw._node_permission_flags(str(bin_v1)) == ()  # same realpath!
    assert calls == 1

    # 2. Change mtime_ns -> invalidates cache
    stat_before = bin_v1.stat()
    os.utime(bin_v1, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000))
    assert await acw._node_permission_flags(str(link)) == ("--experimental-permission",)
    assert calls == 2

    # 3. Change file size (keep mtime_ns identical) -> invalidates cache
    stat_mid = bin_v1.stat()
    bin_v1.write_bytes(b"version-1-longer-binary")
    os.utime(bin_v1, ns=(stat_mid.st_atime_ns, stat_mid.st_mtime_ns))
    assert await acw._node_permission_flags(str(link)) == ("--permission",)
    assert calls == 3

    # 4. Retarget symlink (realpath changes) -> invalidates cache
    link.unlink()
    link.symlink_to(bin_v2)
    assert await acw._node_permission_flags(str(link)) == ("--permission",)
    assert calls == 4


async def test_node_permission_cache_is_bounded_with_lru_eviction(tmp_path, monkeypatch):
    calls = 0

    async def spawn(*args, **kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"Node v18\n", b"")))

    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)

    limit = acw._NODE_PERMISSION_CACHE_MAX
    binaries = [_make_fake_node(tmp_path / f"node-{i}", f"bin-{i}".encode()) for i in range(limit + 3)]
    for b in binaries[:limit]:
        assert await acw._node_permission_flags(str(b)) == ()
    assert calls == limit
    # Touch binary 0 so binary 1 becomes the least recently used.
    assert await acw._node_permission_flags(str(binaries[0])) == ()
    assert calls == limit
    # Insert one more binary -> evicts binary 1, keeps binary 0.
    assert await acw._node_permission_flags(str(binaries[limit])) == ()
    assert calls == limit + 1
    assert await acw._node_permission_flags(str(binaries[0])) == ()
    assert calls == limit + 1
    # Binary 1 was evicted -> must re-probe.
    assert await acw._node_permission_flags(str(binaries[1])) == ()
    assert calls == limit + 2
    cache, _ = acw._node_cache_state(spawn)
    assert len(cache) == limit


def test_challenge_cache_defaults_validation_lru_and_expiry_cleanup():
    default = ChallengeCache()
    assert default.max_entries == 256

    for bad_ttl in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            ChallengeCache(ttl=bad_ttl)
    for bad_max in (0, -5, True, 1.5):
        with pytest.raises(ValueError):
            ChallengeCache(max_entries=bad_max)

    clock = [100.0]
    cache = ChallengeCache(ttl=60, max_entries=3, clock=lambda: clock[0])

    source = {"acw_tc": "v1"}
    cache.put("SiteA.example", "http://p1:80", source)
    source["acw_tc"] = "mutated-source"
    assert cache.get("sitea.example", "http://p1:80") == {"acw_tc": "v1"}

    cache.put("siteb.example", "http://p1:80", {"acw_tc": "v2"})
    cache.put("sitec.example", "http://p1:80", {"acw_tc": "v3"})
    assert len(cache) == 3

    # Touch sitea so siteb becomes LRU.
    got = cache.get("sitea.example", "http://p1:80")
    assert got == {"acw_tc": "v1"}
    got["acw_tc"] = "mutated-returned"
    assert cache.get("sitea.example", "http://p1:80") == {"acw_tc": "v1"}

    # Inserting 4th entry evicts LRU (siteb), keeping sitea & sitec.
    cache.put("sited.example", "http://p1:80", {"acw_tc": "v4"})
    assert len(cache) == 3
    assert cache.get("siteb.example", "http://p1:80") is None
    assert cache.get("sitea.example", "http://p1:80") == {"acw_tc": "v1"}
    assert cache.get("sitec.example", "http://p1:80") == {"acw_tc": "v3"}
    assert cache.get("sited.example", "http://p1:80") == {"acw_tc": "v4"}

    # Host|proxy isolation stays strict.
    assert cache.get("sitea.example", "http://p2:80") is None
    assert cache.get("sitea.example", None) is None


def test_challenge_cache_purges_expired_before_evicting_live_entries():
    clock = [0.0]
    cache = ChallengeCache(ttl=10, max_entries=2, clock=lambda: clock[0])
    cache.put("old.example", None, {"acw_tc": "old"})
    clock[0] = 5.0
    cache.put("fresh.example", None, {"acw_tc": "fresh"})
    clock[0] = 10.0  # old.example is now expired; fresh.example expires at 15.0.
    cache.put("new.example", None, {"acw_tc": "new"})
    assert len(cache) == 2
    assert cache.get("old.example", None) is None
    assert cache.get("fresh.example", None) == {"acw_tc": "fresh"}
    assert cache.get("new.example", None) == {"acw_tc": "new"}
