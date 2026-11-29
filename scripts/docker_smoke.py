#!/usr/bin/env python3
"""Check a local image with temporary fake config and the offline Node fixture."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import time
import uuid


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, text=True, capture_output=True, timeout=30, **kwargs).stdout.strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="agentrouter-checkin:0.1.0a1")
    args = parser.parse_args(argv)
    name = "agentrouter-checkin-smoke-" + uuid.uuid4().hex[:12]
    try:
        docker("run", "-d", "--name", name, "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
               "--tmpfs", "/tmp:size=64m,mode=1777", "--tmpfs", "/app/data:uid=10001,gid=10001,mode=0700",
               "--tmpfs", "/app/.secrets:uid=10001,gid=10001,mode=0700",
               "-e", "ADMIN_TOKEN=offline-smoke-fake-token-with-no-real-access", "-e", "ENABLE_BACKGROUND_TASKS=false",
               "-e", "PUBLIC_BASE_URL=https://checkin.example.com", args.image)
        ready = False
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            try:
                response = docker("exec", name, "python", "-c", "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read().decode())")
                if json.loads(response) == {"status": "ok"}:
                    ready = True
                    break
            except (subprocess.CalledProcessError, ValueError):
                pass
            time.sleep(1)
        assert ready, "Container readiness did not become healthy"
        assert docker("exec", name, "id", "-u") == "10001"
        fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/challenge_jsl.html"
        code = "import asyncio,sys; from checkin_app.providers.waf.acw import solve_via_node; value,method=asyncio.run(solve_via_node(sys.stdin.read())); assert value == '6ad8112efe45e461da7f3ef7cb9ecb31e2ecd189', method; print('Node fixture: verified')"
        print(docker("exec", "-i", name, "python", "-c", code, input=fixture.read_text()))
        print("Container health: ok; UID: 10001; temporary fake credentials only")
    finally:
        assert name.startswith("agentrouter-checkin-smoke-")
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)


if __name__ == "__main__":
    main()
