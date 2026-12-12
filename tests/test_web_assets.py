"""Authenticated, content-addressed offline assets and static-only compression."""
from __future__ import annotations

import gzip
import hashlib
import importlib
from importlib import metadata
import os
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient
from starlette.datastructures import MutableHeaders

from checkin_app.web import WebSettings, create_app
from checkin_app.web.assets import AssetURLs, IMMUTABLE_CACHE_CONTROL, VERSION_LENGTH, merge_vary
from checkin_app.web.runtime import WebServices

web_module = importlib.import_module("checkin_app.web.app")
TOKEN = "asset-test-admin-token"
HTMX_SHA256 = "d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717"


def _services():
    return WebServices(SimpleNamespace(list_accounts=lambda: []),
                       SimpleNamespace(list_batches=lambda limit=10: []),
                       SimpleNamespace(list_sites=lambda: []), SimpleNamespace())


@pytest.fixture
def assets(tmp_path, monkeypatch):
    # Work only in test-owned copies: other frontend agents may edit their files.
    root = tmp_path / "web"
    shutil.copytree(web_module._ROOT / "static", root / "static")
    shutil.copytree(web_module._ROOT / "templates", root / "templates")
    monkeypatch.setattr(web_module, "_ROOT", root)
    settings = WebSettings(_env_file=None, admin_token=TOKEN, background_tasks_enabled=False)
    app = create_app(settings, services=_services())

    @app.get("/asset-test-html")
    def credential_html():
        return HTMLResponse("<html>private credential form" + "x" * 2000 + "</html>", headers={"Vary": "Origin"})

    @app.get("/asset-test-error")
    def service_error():
        return JSONResponse({"detail": "unavailable", "padding": "x" * 2000}, status_code=503)

    with TestClient(app) as client:
        client.headers["X-Admin-Token"] = TOKEN
        yield SimpleNamespace(client=client, root=root, urls=AssetURLs(root / "static"), app=app)


def _url(assets, name="app.css", version="correct"):
    url = assets.urls(name)
    if version == "missing":
        return urlsplit(url).path
    if version == "wrong":
        return urlsplit(url).path + "?v=" + "0" * VERSION_LENGTH
    if version == "duplicate":
        return url + "&v=wrong"
    return url


def _vary(response):
    return {item.strip().lower() for item in response.headers.get("vary", "").split(",")}


@pytest.mark.parametrize("name", ["app.css", "app.js", "login.js", "theme.js", "schedules.css", "schedules.js", "htmx.min.js"])
def test_static_url_hashes_real_content(assets, name):
    content = (assets.root / "static" / name).read_bytes()
    expected = hashlib.sha256(content).hexdigest()[:VERSION_LENGTH]
    assert assets.urls(name) == f"/static/{name}?v={expected}"
    response = assets.client.get(assets.urls(name))
    assert response.status_code == 200 and response.content == content
    assert response.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    assert "set-cookie" not in response.headers


def test_static_url_is_lazy_and_sees_new_and_changed_content(tmp_path):
    root = tmp_path / "static"
    root.mkdir()
    urls = AssetURLs(root)
    for name in ("theme.js", "favicon.svg"):
        assert urls(name) == f"/static/{name}"
        path = root / name
        path.write_bytes(b"first")
        before = urls(name)
        original_stat = path.stat()
        path.write_bytes(b"other")  # Same size and mtime: hashing must use bytes.
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert urls(name) != before
        assert urls(name).endswith(hashlib.sha256(b"other").hexdigest()[:VERSION_LENGTH])
    assert urls("not-created.js") == "/static/not-created.js"
    assert urls("nested/missing.css") == "/static/nested/missing.css"


@pytest.mark.parametrize("name", ["", "../README.md", "/app.css", "sub/../app.css", "sub//app.css", "./app.css",
                                  r"..\README.md", "%2e%2e/README.md", "app.css?v=evil", "https://example.test/x", "x\x00.js", None])
def test_static_url_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(ValueError, match="Invalid static asset name"):
        AssetURLs(tmp_path)(name)


def test_static_url_never_reads_external_symlinks(tmp_path):
    root = tmp_path / "static"
    root.mkdir()
    external = tmp_path / "private"
    external.write_text("secret")
    (root / "outside.js").symlink_to(external)
    with pytest.raises(ValueError):
        AssetURLs(root)("outside.js")


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("version", ["correct", "wrong", "missing", "duplicate"])
def test_cache_requires_exact_version_and_never_sets_cookie(assets, method, version):
    response = assets.client.request(method, _url(assets, version=version))
    assert response.status_code == 200
    assert response.headers["cache-control"] == (IMMUTABLE_CACHE_CONTROL if version == "correct" else "no-store")
    assert "public" not in response.headers["cache-control"]
    assert "set-cookie" not in response.headers
    assert not assets.client.cookies
    assert {"hx-request", "cookie", "accept-encoding"} <= _vary(response)
    if method == "HEAD":
        assert not response.content


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("version", ["correct", "wrong", "missing", "duplicate"])
def test_conditional_304_keeps_correct_policy_and_vary(assets, method, version):
    url = _url(assets, version=version)
    initial = assets.client.get(url, headers={"Accept-Encoding": "gzip"})
    response = assets.client.request(method, url, headers={"If-None-Match": initial.headers["etag"], "Accept-Encoding": "gzip"})
    assert response.status_code == 304 and not response.content
    assert response.headers["etag"] == initial.headers["etag"]
    assert response.headers["cache-control"] == (IMMUTABLE_CACHE_CONTROL if version == "correct" else "no-store")
    assert {"hx-request", "cookie", "accept-encoding"} <= _vary(response)
    assert "set-cookie" not in response.headers


def test_last_modified_304_and_changed_content_gets_new_etag(assets):
    url = assets.urls("app.js")
    initial = assets.client.get(url)
    response = assets.client.get(url, headers={"If-Modified-Since": initial.headers["last-modified"]})
    assert response.status_code == 304
    assert response.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    path = assets.root / "static" / "app.js"
    data = path.read_bytes()
    before = path.stat()
    path.write_bytes(b" " + data[1:])
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    response = assets.client.get(url, headers={"If-None-Match": initial.headers["etag"]})
    assert response.status_code == 200
    assert response.headers["etag"] != initial.headers["etag"]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("token", [None, "wrong", " "])
def test_auth_failures_cannot_cache_known_or_missing_assets(assets, method, token):
    assets.client.headers.pop("X-Admin-Token")
    headers = {"X-Admin-Token": token} if token is not None else {}
    for url in (assets.urls("app.css"), "/static/not-existing.js?v=" + "0" * VERSION_LENGTH):
        response = assets.client.request(method, url, headers=headers)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"
        assert "content-encoding" not in response.headers
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_missing_configured_token_stays_no_store(method):
    settings = WebSettings(_env_file=None, admin_token="", background_tasks_enabled=False)
    with TestClient(create_app(settings, services=_services())) as client:
        response = client.request(method, "/static/app.css?v=" + "0" * VERSION_LENGTH, headers={"Accept-Encoding": "gzip"})
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert "content-encoding" not in response.headers


@pytest.mark.parametrize("path", ["/static/not-existing.js?v=" + "0" * VERSION_LENGTH,
                                  "/static/%2e%2e/README.md?v=" + "0" * VERSION_LENGTH,
                                  "/static/%252e%252e/README.md", "/static/app.css/extra", "/static/"])
def test_missing_and_traversing_assets_stay_no_store(assets, path):
    response = assets.client.get(path, headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert "content-encoding" not in response.headers


def test_external_symlink_not_served(assets):
    outside = assets.root / "private.txt"
    outside.write_text("private")
    (assets.root / "static" / "outside.js").symlink_to(outside)
    response = assets.client.get("/static/outside.js?v=" + "0" * VERSION_LENGTH)
    assert response.status_code == 404 and response.headers["cache-control"] == "no-store"
    assert "private" not in response.text


def test_symlink_loop_is_rejected_without_server_error(assets):
    (assets.root / "static" / "loop.js").symlink_to("loop.js")
    with pytest.raises(ValueError):
        assets.urls("loop.js")
    response = assets.client.get("/static/loop.js?v=" + "0" * VERSION_LENGTH)
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("name", ["app.css", "app.js", "htmx.min.js"])
def test_static_gzip_round_trip_and_identity_vary(assets, name):
    content = (assets.root / "static" / name).read_bytes()
    with assets.client.stream("GET", assets.urls(name), headers={"Accept-Encoding": "gzip"}) as response:
        raw = b"".join(response.iter_raw())
        assert response.headers["content-encoding"] == "gzip"
        assert gzip.decompress(raw) == content
        assert len(raw) < len(content)
        assert int(response.headers["content-length"]) == len(raw)
        assert response.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
        assert {"hx-request", "cookie", "accept-encoding"} <= _vary(response)
    identity = assets.client.get(assets.urls(name), headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in identity.headers
    assert identity.content == content
    assert "accept-encoding" in _vary(identity)


@pytest.mark.parametrize('size', [65536, 65537, 256 * 1024, 256 * 1024 + 1])
def test_gzip_length_is_exact_at_chunk_boundaries_and_large_assets_stream(assets, size):
    body = b'a' * size
    (assets.root / 'static' / 'boundary.css').write_bytes(body)
    with assets.client.stream('GET', assets.urls('boundary.css'), headers={'Accept-Encoding': 'gzip'}) as response:
        raw = b''.join(response.iter_raw())
        assert gzip.decompress(raw) == body
        if size <= 256 * 1024:
            assert response.headers['content-length'] == str(len(raw))
        else:
            assert 'content-length' not in response.headers


@pytest.mark.parametrize("encoding", ["gzip;q=0", "br, gzip;q=0", "*;q=1, gzip;q=0", "gzip;q=invalid"])
def test_disabled_gzip_not_selected(assets, encoding):
    response = assets.client.get(assets.urls("htmx.min.js"), headers={"Accept-Encoding": encoding})
    assert "content-encoding" not in response.headers
    assert response.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL


def test_ranges_and_other_methods_not_immutable(assets):
    response = assets.client.get(assets.urls("app.css"), headers={"Range": "bytes=0-9", "Accept-Encoding": "gzip"})
    assert response.status_code == 206 and len(response.content) == 10
    assert response.headers["cache-control"] == "no-store"
    assert "content-encoding" not in response.headers
    response = assets.client.post(assets.urls("app.css"))
    assert response.status_code == 405 and response.headers["cache-control"] == "no-store"


def test_html_services_and_errors_remain_uncompressed_no_store(assets):
    for path, status in (("/asset-test-html", 200), ("/accounts", 200), ("/asset-test-error", 503), ("/does-not-exist", 404)):
        response = assets.client.get(path + "?v=" + "0" * VERSION_LENGTH, headers={"Accept-Encoding": "gzip"})
        assert response.status_code == status
        assert response.headers["cache-control"] == "no-store"
        assert "content-encoding" not in response.headers
    assert "origin" in _vary(assets.client.get("/asset-test-html"))
    assert assets.client.cookies.get("checkin_csrf")


def test_merge_vary_preserves_case_insensitive_unique_tokens_and_wildcard():
    headers = MutableHeaders(raw=[(b"vary", b"Origin, Accept-Encoding"), (b"vary", b"Cookie")])
    merge_vary(headers, "HX-Request", "Cookie", "accept-encoding")
    assert headers["vary"] == "Origin, Accept-Encoding, Cookie, HX-Request"
    assert len(headers.getlist("vary")) == 1
    headers["vary"] = "*"
    merge_vary(headers, "Cookie")
    assert headers["vary"] == "*"


def test_static_url_is_registered_in_jinja_even_before_optional_assets_exist(assets):
    import inspect
    for name in ("theme.js", "favicon.svg"):
        path = assets.root / "static" / name
        if path.exists():
            path.unlink()
    # Recreate the app after removing optional assets; startup must not prehash.
    with TestClient(create_app(assets.app.state.settings, services=_services())) as client:
        response = client.get("/accounts", headers={"X-Admin-Token": TOKEN})
        assert response.status_code == 200
    assert 'templates.env.globals["static_url"] = asset_urls' in inspect.getsource(web_module.create_app)
    assert "?v=" in response.text


def test_official_htmx_2_0_11_exact_bytes_license_and_notice(assets):
    content = (assets.root / "static" / "htmx.min.js").read_bytes()
    assert b'version:"2.0.11"' in content
    assert hashlib.sha256(content).hexdigest() == HTMX_SHA256
    assert len(content) == 52182
    assert "Zero-Clause BSD" in (assets.root / "static" / "HTMX-LICENSE.txt").read_text()
    notice_path = Path("THIRD_PARTY_NOTICES.md")
    if not notice_path.is_file():
        # The isolated release verifier deliberately has no source checkout.
        # Hatch ships the notice in the installed wheel's license metadata.
        distribution = metadata.distribution("agentrouter-checkin")
        notice = next(entry for entry in distribution.files or () if entry.name == "THIRD_PARTY_NOTICES.md")
        notice_path = Path(distribution.locate_file(notice))
    notices = notice_path.read_text(encoding="utf-8")
    assert "HTMX 2.0.11" in notices and HTMX_SHA256 in notices
    assert "https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.11.tgz" in notices


def test_nginx_keeps_static_auth_private_cache_and_static_only_gzip():
    config = Path("deploy/nginx.conf").read_text()
    static = config.split("location ^~ /static/ {", 1)[1].split("\n    }", 1)[0]
    business = config.split("    location / {", 1)[1].split("\n    }", 1)[0]
    assert "gzip off;" in config and "gzip on;" in static and "gzip on;" not in business
    assert "gzip_vary on;" in static
    gzip_types = re.search(r"gzip_types\s+([^;]+);", static).group(1).split()
    assert "text/html" not in gzip_types and {"text/css", "application/javascript", "text/javascript"} <= set(gzip_types)
    assert "proxy_cache off;" in static and "proxy_hide_header Set-Cookie;" in static
    assert "include /etc/nginx/snippets/checkin-admin-token.conf;" in static
    assert "auth_basic" in config and "alias " not in static
    assert "map $upstream_http_cache_control $checkin_static_cache_control" in config
    assert '""      "no-store";' in config
    assert "add_header Cache-Control $checkin_static_cache_control always;" in static
    assert 'add_header Cache-Control "no-store" always;' in business
