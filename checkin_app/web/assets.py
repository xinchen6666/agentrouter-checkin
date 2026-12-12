"""Content-addressed local assets; compression is never applied to business HTML."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from starlette.datastructures import Headers, QueryParams
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from starlette.types import Receive, Scope, Send

VERSION_LENGTH = 20  # 80 bits, derived from the actual file bytes, not its mtime.
IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"
_COMPRESSIBLE_SUFFIXES = {".css", ".js"}
_SAFE_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+\Z")


def merge_vary(headers, *names: str) -> None:
    """Preserve all existing Vary fields, including middleware Accept-Encoding."""
    values = [value.strip() for field in headers.getlist("vary") for value in field.split(",") if value.strip()]
    if "*" in values:
        headers["Vary"] = "*"
        return
    result: list[str] = []
    seen: set[str] = set()
    for value in [*values, *names]:
        if value.lower() not in seen:
            result.append(value)
            seen.add(value.lower())
    headers["Vary"] = ", ".join(result)


class AssetURLs:
    """Lazy Jinja helper: new assets need not exist at app construction time.

    Missing (but safe) names keep their offline local URL without a version and
    therefore cannot receive immutable caching. Invalid/traversing names raise
    ValueError; external symlinks are never hashed or served.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve()

    def path(self, name: str) -> Path:
        if not isinstance(name, str) or not name:
            raise ValueError("Invalid static asset name")
        parts = name.split("/")
        if any(part in {"", ".", ".."} or not _SAFE_COMPONENT.fullmatch(part) for part in parts):
            raise ValueError("Invalid static asset name")
        try:
            path = (self.directory / name).resolve()
        except (OSError, RuntimeError):
            raise ValueError("Invalid static asset name") from None
        if not path.is_relative_to(self.directory):
            raise ValueError("Invalid static asset name")
        return path

    def digest(self, name: str) -> str | None:
        path = self.path(name)
        try:
            with path.open("rb") as source:
                return hashlib.file_digest(source, "sha256").hexdigest()
        except (OSError, ValueError):
            # Missing/unreadable files are unversioned, never an app-start error.
            return None

    def __call__(self, name: str) -> str:
        digest = self.digest(name)
        return f"/static/{name}" + (f"?v={digest[:VERSION_LENGTH]}" if digest else "")


def _accepts_gzip(value: str) -> bool:
    """Respect explicit q=0 (Starlette's substring selection alone does not)."""
    qualities: dict[str, float] = {}
    for entry in value.lower().split(","):
        encoding, *parameters = entry.strip().split(";")
        quality = 1.0
        for parameter in parameters:
            key, _, raw = parameter.strip().partition("=")
            if key == "q":
                try:
                    quality = float(raw)
                    if not 0 <= quality <= 1:
                        quality = 0.0
                except ValueError:
                    quality = 0.0
        qualities[encoding] = min(quality, qualities.get(encoding, 1.0))
    return qualities.get("gzip", qualities.get("*", 0.0)) > 0


class StaticAssets(StaticFiles):
    """Mark real static responses for the *outer authenticated* cache policy.

    Starlette supplies conditional requests/ranges and streaming GZipMiddleware;
    gzip wraps only successful CSS/JS FileResponse objects, not errors or HTML.
    Content-based weak ETags remain valid across identity/gzip representations.
    """

    def __init__(self, urls: AssetURLs) -> None:
        super().__init__(directory=urls.directory, html=False, follow_symlink=False)
        self.urls = urls

    def file_response(self, full_path, stat_result, scope: Scope, status_code: int = 200) -> Response:
        name = str(Path(full_path).relative_to(self.urls.directory).as_posix())
        digest = self.urls.digest(name)
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result)
        if digest:
            response.headers["ETag"] = f'W/"{digest}"'
        if Path(name).suffix.lower() in _COMPRESSIBLE_SUFFIXES:
            merge_vary(response.headers, "Accept-Encoding")
        versions = QueryParams(scope.get("query_string", b"")).getlist("v")
        scope.setdefault("state", {})["static_asset"] = {
            "version_matches": bool(digest and len(versions) == 1 and versions[0] == digest[:VERSION_LENGTH]),
        }
        # StaticFiles' matcher strips W/ from request tags; match weak validators
        # against a temporary strong form without changing the response ETag.
        conditional_headers = Headers({**dict(response.headers), "etag": f'"{digest}"'}) if digest else response.headers
        if self.is_not_modified(conditional_headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return
        # Reject before StaticFiles normalizes path components; never hash a
        # traversal, backslash, percent-encoded second hop or external symlink.
        path = scope["path"]
        mount_path = scope.get("root_path", "")
        if mount_path and path.startswith(mount_path + "/"):
            path = path[len(mount_path):]
        try:
            self.urls.path(path.lstrip("/"))
        except ValueError:
            raise HTTPException(status_code=404) from None
        if not self.config_checked:
            await self.check_config()
            self.config_checked = True
        response = await self.get_response(self.get_path(scope), scope)
        if (scope["method"] == "GET" and isinstance(response, FileResponse)
                and response.status_code == 200
                and Path(response.path).suffix.lower() in _COMPRESSIBLE_SUFFIXES):
            # FileResponse streams at 64 KiB by default, at which point gzip
            # cannot report the encoded length. Keep console-sized assets in
            # one bounded read (an exact chunk also signals 'more_body').
            if response.stat_result.st_size <= 256 * 1024:
                response.chunk_size = max(response.chunk_size, response.stat_result.st_size + 1)
            headers = [(key, value) for key, value in scope["headers"] if key.lower() != b"accept-encoding"]
            headers.append((b"accept-encoding", b"gzip" if _accepts_gzip(Headers(scope=scope).get("accept-encoding", "")) else b"identity"))
            await GZipMiddleware(response, minimum_size=500, compresslevel=6)({**scope, "headers": headers}, receive, send)
        else:
            await response(scope, receive, send)
