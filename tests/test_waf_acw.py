"""D-03：真实挑战算法和 host|proxy 分桶回归。"""

from pathlib import Path
import shutil

import pytest

from checkin_app.providers.waf.acw import COOKIE_NAME, ChallengeCache, looks_like_challenge, solve, solve_via_node

EXPECTED = "6ad8112efe45e461da7f3ef7cb9ecb31e2ecd189"


def test_real_challenge_fixture():
    html = Path(__file__).with_name("fixtures").joinpath("challenge_jsl.html").read_text()
    assert looks_like_challenge(html)
    assert solve(html) == (EXPECTED, "canonical")


def test_challenge_cache_buckets_and_ttl():
    # D-03：同 host 不同 proxy、不同 host 都不能共享 IP 绑定的挑战 Cookie。
    clock = [10.0]
    cache = ChallengeCache(ttl=1800, clock=lambda: clock[0])
    cache.put("anyrouter.top", "http://proxy-one:80", {"acw_tc": "one"})
    cache.put("anyrouter.top", "http://proxy-two:80", {"acw_tc": "two"})
    assert cache.get("anyrouter.top", "http://proxy-one:80") == {"acw_tc": "one"}
    assert cache.get("anyrouter.top", "http://proxy-two:80") == {"acw_tc": "two"}
    assert cache.get("other.top", "http://proxy-one:80") is None
    assert cache.get("anyrouter.top") is None
    entry = cache.get("anyrouter.top", "http://proxy-one:80")
    entry["acw_tc"] = "mutated"
    assert cache.get("anyrouter.top", "http://proxy-one:80") == {"acw_tc": "one"}
    clock[0] += 1800
    assert cache.get("anyrouter.top", "http://proxy-one:80") is None


@pytest.mark.skipif(shutil.which("node") is None, reason="未安装 Node")
async def test_node_real_fixture_and_no_credential_globals():
    html = Path(__file__).with_name("fixtures").joinpath("challenge_jsl.html").read_text()
    assert await solve_via_node(html) == (EXPECTED, "node")
    html = f'<script>if(typeof process === "undefined" && typeof require === "undefined" && !document.cookie && typeof fetch === "undefined") document.cookie="{COOKIE_NAME}=abcdef0123456789";</script>'
    assert await solve_via_node(html) == ("abcdef0123456789", "node")


@pytest.mark.skipif(shutil.which("node") is None, reason="未安装 Node")
async def test_node_timeout_stops_infinite_loop():
    assert await solve_via_node("<script>while(true){}</script>") == (None, "node-no-cookie")
