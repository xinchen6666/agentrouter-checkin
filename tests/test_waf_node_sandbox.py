"""Node 18/20/current capability compatibility and OS sandbox guarantees."""
import asyncio
import ctypes.util
import errno
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from checkin_app.providers.waf import acw


@pytest.mark.parametrize("help_text,expected", [
    (b"Node.js v18\n  --no-addons\n", ()),
    (b"Node.js v20\n  --experimental-permission  enable permission model\n", ("--experimental-permission",)),
    (b"Node.js v22\n  --permission  enable permission model\n  --experimental-permission\n", ("--permission",)),
])
async def test_node_capability_selection_keeps_all_sandbox_layers(monkeypatch, help_text, expected):
    calls = []
    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        payload = help_text if "--help" in args else json.dumps([acw.COOKIE_NAME + "=abcdef0123456789"]).encode()
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(payload, b"")))
    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)
    result = await acw.solve_via_node("<script>document.cookie='challenge';</script>", node_path="/usr/bin/node")
    assert result == ("abcdef0123456789", "node")
    assert len(calls) == 2 and calls[0][0] == ("/usr/bin/node", "--help")
    arguments = calls[1][0]
    assert arguments[1:1 + len(expected)] == expected
    assert ("--permission" in arguments) == ("--permission" in expected)
    assert ("--experimental-permission" in arguments) == ("--experimental-permission" in expected)
    assert "--no-addons" in arguments and "--max-old-space-size=32" in arguments
    assert "vm.createContext(Object.create(null)" in arguments[-1]
    for _, options in calls:
        assert options["env"] == {} and options["preexec_fn"] is acw._node_limits
        assert options["stderr"] == asyncio.subprocess.DEVNULL
        assert "checkin-waf-" in options["cwd"]


async def test_failed_node_probe_does_not_execute_remote_script(monkeypatch):
    process = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", b"private-error")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)
    assert await acw.solve_via_node("<script>private-script</script>", node_path="/usr/bin/node") == (None, "node-failed")
    spawn.assert_awaited_once()
    assert spawn.call_args.args == ("/usr/bin/node", "--help")


async def test_probe_timeout_kills_and_reaps_without_executing_challenge(monkeypatch):
    process = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=[asyncio.TimeoutError(), (b"", b"")]), kill=Mock())
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", spawn)
    assert await acw.solve_via_node("<script>private-script</script>", node_path="/usr/bin/node") == (None, "node-timeout")
    process.kill.assert_called_once()
    assert process.communicate.await_count == 2 and spawn.await_count == 1


async def test_cancellation_kills_and_reaps_solver(monkeypatch):
    probe = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"Node 18\n", b"")))
    solver = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=[asyncio.CancelledError(), (b"", b"")]), kill=Mock())
    monkeypatch.setattr(acw.asyncio, "create_subprocess_exec", AsyncMock(side_effect=[probe, solver]))
    with pytest.raises(asyncio.CancelledError):
        await acw.solve_via_node("<script>private-script</script>", node_path="/usr/bin/node")
    solver.kill.assert_called_once()
    assert solver.communicate.await_count == 2


@pytest.mark.skipif(sys.platform != "linux" or not ctypes.util.find_library("seccomp"), reason="Linux libseccomp required")
def test_os_sandbox_blocks_network_file_output_and_inherited_environment(tmp_path):
    code = """
import errno, json, os, resource, socket
# Python may synthesize LC_CTYPE while coercing its own locale; no parent
# environment variable may survive exec. Node receives env={} in the tests above.
result = {'environment_empty': not (set(os.environ) - {'LC_CTYPE'}), 'file_limit': resource.getrlimit(resource.RLIMIT_FSIZE)[0]}
try:
    socket.socket()
except OSError as error:
    result['network_errno'] = error.errno
try:
    with open('output', 'wb') as stream:
        stream.write(b'blocked')
        stream.flush()
except OSError as error:
    result['file_errno'] = error.errno
print(json.dumps(result))
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env={}, preexec_fn=acw._node_limits,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"environment_empty": True, "file_limit": 0,
                                        "network_errno": errno.EPERM, "file_errno": errno.EFBIG}
    assert (tmp_path / "output").stat().st_size == 0
