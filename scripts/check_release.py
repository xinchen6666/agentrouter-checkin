#!/usr/bin/env python3
"""Build an isolated wheel/sdist checkout and test it with locked dependencies.

This script uses a new venv and provisions only the hash-locked dependencies.
An optional local wheelhouse keeps the entire verification offline. Each built
artifact is force-installed with --no-deps; no checkout source is on PYTHONPATH.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def run(command, cwd, env):
    subprocess.run([str(item) for item in command], cwd=cwd, env=env, check=True)


def check_archive_paths(names):
    """Reject accidental operator files without echoing private filenames to CI."""
    private = {".ssh", ".deploy", ".secrets", "private", "backups", "id_ed25519", "id_ecdsa", "id_rsa", "known_hosts"}
    for name in names:
        path = PurePosixPath(name.lower())
        if (path.is_absolute() or ".." in path.parts or private.intersection(path.parts)
                or any(part.endswith(".auto-backups") for part in path.parts)
                or (path.name.startswith(".env") and path.name != ".env.example")
                or path.name.endswith((".key", ".pem", ".p12", ".pfx", ".ppk", ".bak", ".backup", ".local", ".local.conf"))
                or path.match("*.db*") or path.match("*.sqlite*")
                or path.match("checkin-????-??-??_????-??-??*.csv")):
            raise ValueError("Private or unsafe file in distribution; audit locally before publishing")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="保留临时发布验证目录")
    parser.add_argument("--wheelhouse", type=Path, help="已下载锁定依赖的本地wheel目录")
    args = parser.parse_args(argv)
    target = Path(tempfile.mkdtemp(prefix="agentrouter-checkin-release-"))
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("FEISHU_", "TELEGRAM_", "VERIFY_"))}
    environment.update(PYTHONPATH="", ENABLE_BACKGROUND_TASKS="false", ADMIN_TOKEN="offline-release-test-token")
    try:
        run([sys.executable, "-m", "build", "--no-isolation", "--outdir", target / "dist"], ROOT, environment)
        wheel = next((target / "dist").glob("*.whl"))
        archive = next((target / "dist").glob("*.tar.gz"))
        with zipfile.ZipFile(wheel) as stream:
            names = stream.namelist()
            check_archive_paths(names)
            for required in ("LICENSE", "THIRD_PARTY_NOTICES.md", "HTMX-LICENSE.txt"):
                assert any(name.endswith(required) for name in names), required
            assert not any(name.startswith(("poc/", "reference/", "docs/")) for name in names)
        with tarfile.open(archive) as stream:
            names = stream.getnames()
            check_archive_paths(names)
            assert any(name.endswith("/.env.example") for name in names)
            assert not any("/poc/" in name or "/reference/" in name or "/docs/FINAL_PLAN.md" in name for name in names)
            for required_doc in ("README.md", "CHANGELOG.md", "SECURITY.md", "docs/DEPLOYMENT.md", "docs/ARCHITECTURE.md", "docs/RELEASE_NOTES.md", "docs/WAF_FALLBACK.md", "docs/MAINTENANCE.md"):
                assert any(name.endswith(required_doc) for name in names), required_doc
            assert any(name.endswith("tests/fixtures/challenge_jsl.html") for name in names)
            stream.extractall(target / "source", filter="data")
        source = next((target / "source").iterdir())
        assert not (source / "poc").exists() and not (source / "reference").exists()
        run([sys.executable, "-m", "venv", target / "venv"], target, environment)
        python = target / "venv/bin/python"
        install = [python, "-m", "pip", "install", "--require-hashes", "--only-binary=:all:", "-r", source / "requirements-dev.lock"]
        if args.wheelhouse:
            install.extend(["--no-index", "--find-links", args.wheelhouse.resolve()])
        run(install, target, environment)
        run([python, "-m", "pip", "check"], target, environment)
        run([python, "-m", "pip", "install", "--no-deps", "--force-reinstall", wheel], target, environment)
        # Separate test tree, containing no production source or root pytest config.
        test_root = target / "installed-tests"
        test_root.mkdir()
        shutil.copytree(source / "tests", test_root / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "scripts", test_root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "deploy", test_root / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
        run([python, "-c", "import checkin_app.web.app as app; from pathlib import Path; import sys; assert str(Path(app.__file__).resolve()).startswith(sys.prefix), app.__file__; print('Installed wheel import:', app.__file__)"], target, environment)
        run([python, "-m", "pytest", "-q", "-o", "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function", "-o", "pythonpath=.", "tests"], test_root, environment)
        # Rebuild the sdist with no network/build isolation, then verify install.
        run([python, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "--force-reinstall", archive], target, environment)
        run([python, "-c", "from importlib.metadata import version; assert version('agentrouter-checkin') == '0.3.0'; from checkin_app.web.app import create_app; print('sdist install: ok')"], target, environment)
        run([python, "-m", "pytest", "-q", "-o", "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function", "-o", "pythonpath=.", "tests"], test_root, environment)
        print("Clean wheel/sdist verification passed:", target)
    finally:
        if args.keep:
            print("Artifacts retained:", target)
        else:
            # Resolve and check the generated target before deleting it.
            assert target.parent == Path(tempfile.gettempdir()).resolve() and target.name.startswith("agentrouter-checkin-release-")
            shutil.rmtree(target)


if __name__ == "__main__":
    main()
