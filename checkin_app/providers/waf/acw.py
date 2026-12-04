"""JSL/acw 求解与分桶缓存；D-03 出口隔离，D-06 不重发写请求。"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import errno
import json
import math
import os
import re
import resource
import shutil
import stat
import tempfile
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

STANDARD_KEY = "3000176000856006061501533003690027800375"
COOKIE_NAME = "acw_sc__v2"
UNBOX_ORDER = (
    0x0F, 0x23, 0x1D, 0x18, 0x21, 0x10, 0x01, 0x26, 0x0A, 0x09,
    0x13, 0x1F, 0x28, 0x1B, 0x16, 0x17, 0x19, 0x0D, 0x06, 0x0B,
    0x27, 0x12, 0x14, 0x08, 0x0E, 0x15, 0x20, 0x1A, 0x02, 0x1E,
    0x07, 0x04, 0x11, 0x05, 0x03, 0x1C, 0x22, 0x25, 0x0C, 0x24,
)
_SCRIPT_RE = re.compile(r"(?is)<script[^>]*>(.*?)</script>")
_ARG1_RE = re.compile(r"(?i)\barg1\s*=\s*['\"]([0-9A-Fa-f]{16,64})['\"]")
_HEX40_RE = re.compile(r"[0-9A-Fa-f]{40}")
_LITERAL_RE = re.compile(re.escape(COOKIE_NAME) + r"=([0-9A-Fa-f]{16,64})")


def looks_like_challenge(body: str) -> bool:
    """按内容识别挑战页；D-02/D-06：200 HTML 也可能没有受理动作。"""
    low = (body or "").lower()
    return COOKIE_NAME.lower() in low or ("arg1" in low and "<script" in low)


def unsbox(arg1: str) -> str:
    """按真实脚本的 40 位表置换，D-03 WAF 快速路径。"""
    return "".join(arg1[position - 1] for position in UNBOX_ORDER if position <= len(arg1))


def hex_xor(left: str, right: str) -> str:
    """逐字节异或；D-03 无效种子不输出猜测 Cookie。"""
    try:
        return "".join(f"{int(left[i:i+2], 16) ^ int(right[i:i+2], 16):02x}" for i in range(0, min(len(left), len(right)) - 1, 2))
    except ValueError:
        return ""


def solve(body: str) -> tuple[str | None, str]:
    """纯 Python canonical 求解；D-03 不接触任何账号凭据。"""
    if not looks_like_challenge(body):
        return None, "not-a-challenge"
    literal = _LITERAL_RE.search(body)
    if literal:
        return literal.group(1), "literal"
    scripts = "\n".join(_SCRIPT_RE.findall(body)) or body
    seed = _ARG1_RE.search(scripts)
    if not seed:
        return None, "no-arg1"
    arg1 = seed.group(1)
    if len(arg1) != len(UNBOX_ORDER):
        return None, "short"
    key = next((candidate for candidate in _HEX40_RE.findall(scripts) if candidate.lower() != arg1.lower()), STANDARD_KEY)
    return hex_xor(unsbox(arg1), key) or None, "canonical"


def _node_limits() -> None:
    """D-03：子进程限制 CPU/输出文件，并通过 seccomp 禁止所有网络套接字。"""
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    library = ctypes.util.find_library("seccomp")
    if library is None:
        # [DECISION] 没有内核网络隔离能力时关闭 Node 兜底，要求人工处理。
        raise RuntimeError("Node 求解需要 Linux seccomp")
    lib = ctypes.CDLL(library, use_errno=True)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("seccomp 初始化失败")
    try:
        for name in (b"socket", b"socketpair", b"connect", b"bind", b"listen", b"accept", b"accept4", b"sendto", b"sendmsg", b"sendmmsg"):
            syscall = lib.seccomp_syscall_resolve_name(name)
            if syscall >= 0 and lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, syscall, 0) != 0:
                raise RuntimeError("seccomp 规则设置失败")
        if lib.seccomp_load(context) != 0:
            raise RuntimeError("seccomp 网络隔离失败")
    finally:
        lib.seccomp_release(context)


_NODE_PERMISSION_CACHE_MAX = 32
_DEFAULT_SUBPROCESS_EXEC = asyncio.create_subprocess_exec


@dataclass
class _InflightProbe:
    task: asyncio.Task[tuple[str, ...]]
    waiters: int = 0


_NODE_PERMISSION_CACHE: OrderedDict[tuple[str, int, int], tuple[str, ...]] = OrderedDict()
_NODE_PERMISSION_INFLIGHT: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, int, int], _InflightProbe]
] = weakref.WeakKeyDictionary()
_CUSTOM_SPAWNER_STATE: weakref.WeakKeyDictionary[
    Any,
    tuple[
        OrderedDict[tuple[str, int, int], tuple[str, ...]],
        weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int, int], _InflightProbe]],
    ],
] = weakref.WeakKeyDictionary()


def clear_node_permission_cache() -> None:
    """Clear cached Node permission flag probes."""
    _NODE_PERMISSION_CACHE.clear()
    _CUSTOM_SPAWNER_STATE.clear()


def _node_cache_key(node: str) -> tuple[str, int, int] | None:
    try:
        real = os.path.realpath(node)
        info = os.stat(real)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (real, info.st_mtime_ns, info.st_size)


def _node_cache_state(spawner: Callable[..., Any]):
    if spawner is _DEFAULT_SUBPROCESS_EXEC:
        return _NODE_PERMISSION_CACHE, _NODE_PERMISSION_INFLIGHT
    try:
        state = _CUSTOM_SPAWNER_STATE.get(spawner)
    except TypeError:
        return None, None
    if state is None:
        state = (OrderedDict(), weakref.WeakKeyDictionary())
        _CUSTOM_SPAWNER_STATE[spawner] = state
    return state


async def _probe_node_permission_flags(
    node: str, cwd: str | None, spawner: Callable[..., Any]
) -> tuple[str, ...]:
    cm = nullcontext(cwd) if cwd is not None else tempfile.TemporaryDirectory(prefix="checkin-waf-")
    with cm as probe_cwd:
        probe = await spawner(
            node, "--help", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            cwd=probe_cwd, env={}, preexec_fn=_node_limits,
        )
        try:
            stdout, _ = await asyncio.wait_for(probe.communicate(), timeout=1)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            probe.kill()
            await probe.communicate()
            raise
    if probe.returncode != 0:
        raise RuntimeError("Node capability probe failed")
    for flag in (b"--permission", b"--experimental-permission"):
        if re.search(rb"(?m)^\s+" + flag + rb"(?:[=\s,]|$)", stdout):
            return (flag.decode("ascii"),)
    return ()


async def _node_permission_flags(node: str, cwd: str | None = None) -> tuple[str, ...]:
    """Node 18 has no permission model; Node 20 uses its experimental name.

    Probe the installed binary rather than assume a major version's flag name.
    The probe has the same empty environment and seccomp/resource restrictions.
    Successful results are bounded-cached by (realpath, mtime_ns, size) and
    concurrent probes for the same binary version are coalesced.
    """
    spawner = asyncio.create_subprocess_exec
    cache_key = _node_cache_key(node)
    cache, inflight_by_loop = _node_cache_state(spawner) if cache_key is not None else (None, None)
    if cache_key is None or cache is None or inflight_by_loop is None:
        return await _probe_node_permission_flags(node, cwd, spawner)
    if cache_key in cache:
        cache.move_to_end(cache_key)
        return cache[cache_key]
    loop = asyncio.get_running_loop()
    inflight = inflight_by_loop.setdefault(loop, {})
    entry = inflight.get(cache_key)
    if entry is None:
        holder: list[_InflightProbe] = []

        async def _run_probe() -> tuple[str, ...]:
            try:
                flags = await _probe_node_permission_flags(node, cwd, spawner)
            finally:
                if holder and inflight.get(cache_key) is holder[0]:
                    inflight.pop(cache_key, None)
            cache[cache_key] = flags
            cache.move_to_end(cache_key)
            while len(cache) > _NODE_PERMISSION_CACHE_MAX:
                cache.popitem(last=False)
            return flags

        entry = _InflightProbe(task=asyncio.create_task(_run_probe()))
        holder.append(entry)
        inflight[cache_key] = entry

    entry.waiters += 1
    cancelled = False
    try:
        return await asyncio.shield(entry.task)
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        entry.waiters -= 1
        if cancelled and entry.waiters <= 0 and not entry.task.done():
            entry.task.cancel()
            try:
                await entry.task
            except BaseException:
                pass


async def solve_via_node(body: str, *, node_path: str | None = None) -> tuple[str | None, str]:
    """隔离执行挑战；能力探测最多 1 秒，脚本 CPU/墙钟各最多 3 秒。"""
    scripts = _SCRIPT_RE.findall(body)
    node = node_path or shutil.which("node")
    if not node or not scripts or len(body) > 512_000:
        return None, "node-unavailable"
    # [DECISION] 所有 stub 在 VM 内创建，避免宿主函数 constructor 泄露 process。
    bootstrap = r'''
const __jar = [];
const document = Object.create(null);
Object.defineProperty(document, 'cookie', {
 get() { return __jar.join('; '); },
 set(value) {
  const pair = String(value).split(';')[0].trim();
  if (pair.length < 8192 && __jar.length < 16) __jar.push(pair);
 }
});
const location = {href:'about:blank',reload(){},replace(){},assign(){}};
document.location = location;
document.write = document.writeln = () => {};
globalThis.document = document;
globalThis.location = location;
globalThis.navigator = {userAgent:'Mozilla/5.0 Chrome/138.0.0.0',language:'zh-CN'};
globalThis.window = globalThis.self = globalThis.top = globalThis;
globalThis.setTimeout = globalThis.setInterval = () => 0;
globalThis.clearTimeout = globalThis.clearInterval = globalThis.alert = () => {};
'''
    javascript = (
        "const vm = require('node:vm');\n"
        "const context = vm.createContext(Object.create(null), {codeGeneration:{strings:true,wasm:false}});\n"
        f"vm.runInContext({json.dumps(bootstrap)}, context, {{timeout:500}});\n"
        f"const scripts = {json.dumps(scripts)};\n"
        "const deadline = Date.now() + 2500;\n"
        "for (const script of scripts) {\n"
        " const left = deadline-Date.now(); if(left <= 0) break;\n"
        " try { new vm.Script(script).runInContext(context, {timeout:left}); } catch {}\n"
        "}\n"
        "process.stdout.write(vm.runInContext('JSON.stringify(__jar)', context, {timeout:100}));\n"
    )
    process: asyncio.subprocess.Process | None = None
    try:
        permission_flags = await _node_permission_flags(node)
        with tempfile.TemporaryDirectory(prefix="checkin-waf-") as temp:
            process = await asyncio.create_subprocess_exec(
                node, *permission_flags, "--no-warnings", "--no-addons", "--max-old-space-size=32",
                "--stack-size=512", "-e", javascript,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                cwd=temp, env={}, preexec_fn=_node_limits,
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                process.kill()
                await process.communicate()
                raise
        if process.returncode != 0:
            return None, "node-failed"
        cookies = json.loads(stdout)
        for pair in reversed(cookies):
            match = _LITERAL_RE.fullmatch(pair)
            if match:
                return match.group(1), "node"
        return None, "node-no-cookie"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # 绝不把脚本或 stderr 写进日志，页面可能回显敏感数据（D-07）。
        return None, "node-timeout" if isinstance(exc, asyncio.TimeoutError) else "node-failed"


@dataclass(frozen=True)
class ChallengeEntry:
    """D-03：单个出口桶的 Cookie 副本及过期时间。"""

    cookies: dict[str, str]
    expires_at: float


class ChallengeCache:
    """D-03：键为 host|proxy，TTL 默认 1800 秒，有界 LRU 且只缓存 WAF Cookie。"""

    def __init__(
        self,
        ttl: float = 1800,
        *,
        max_entries: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ChallengeCache ttl must be positive")
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("ChallengeCache max_entries must be a positive integer")
        self.ttl = ttl
        self.max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, ChallengeEntry] = OrderedDict()

    @staticmethod
    def key(host: str, proxy: str | None = None) -> str:
        """D-03 出口不同禁止复用挑战 Cookie。"""
        return f"{host.lower()}|{proxy or ''}"

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, entry in self._entries.items() if now >= entry.expires_at]
        for k in expired:
            self._entries.pop(k, None)

    def get(self, host: str, proxy: str | None = None) -> dict[str, str] | None:
        """D-03 返回拷贝，过期立即删除，命中刷新 LRU。"""
        key = self.key(host, proxy)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() >= entry.expires_at:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return dict(entry.cookies)

    def put(self, host: str, proxy: str | None, cookies: Mapping[str, str]) -> None:
        """D-03 由传输层过滤为 WAF Cookie 后再保存；先清过期再按 LRU 维持上限。"""
        now = self._clock()
        self._purge_expired(now)
        key = self.key(host, proxy)
        self._entries[key] = ChallengeEntry(dict(cookies), now + self.ttl)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    set = put

    def invalidate(self, host: str, proxy: str | None = None) -> None:
        """D-03 失效只清当前出口桶。"""
        self._entries.pop(self.key(host, proxy), None)

    def clear(self) -> None:
        """清理进程缓存（D-03）。"""
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


challenge_cache = ChallengeCache()
CHALLENGE_CACHE = challenge_cache
