"""会话导入与统一脱敏；D-03 保留作用域，D-07 不回显敏感值。"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import shlex
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from checkin_app.providers.types import SessionState

_SENSITIVE_KEYS = frozenset({
    "password", "passwd", "pwd", "secret", "secret_cipher", "token", "access_token",
    "refresh_token", "authorization", "cookie", "cookies", "set-cookie", "session",
    "github_session", "user_session", "csrf", "csrf_token", "code", "state",
    "acw_tc", "cdn_sec_tc", "acw_sc__v2",
})
_ATTRIBUTES = {"domain", "path", "expires", "max-age", "samesite", "secure", "httponly", "host_only"}
_MASK = "***"
_KEY_PATTERN = "|".join(re.escape(key) for key in sorted(_SENSITIVE_KEYS, key=len, reverse=True))
_JSON_SECRET = re.compile(rf'(?i)(["\'](?:{_KEY_PATTERN})["\']\s*:\s*)("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^,}}\s]+)')
_PAIR_SECRET = re.compile(rf'(?i)(\b(?:{_KEY_PATTERN})\s*=\s*)([^;\s,&]+)')
_HEADER_SECRET = re.compile(r"(?im)\b((?:set-cookie|cookie|authorization)\s*:)\s*[^\r\n]*")
_BEARER_SECRET = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9_.+/=:-]+")


def parse_cookie_input(raw: str) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """解析 Cookie/Set-Cookie 整行并分离属性；D-03 不把 domain/path 当 Cookie。"""
    cookies: dict[str, str] = {}
    attributes: dict[str, dict[str, Any]] = {}
    for line in raw.strip().splitlines():
        line = re.sub(r"(?i)^\s*(?:set-cookie|cookie)\s*:\s*", "", line.strip())
        current: str | None = None
        # [DECISION] Cookie 值不允许裸分号；带引号的正常值由 shlex 保留。
        lexer = shlex.shlex(line, posix=True)
        lexer.whitespace = ";"
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            parts = list(lexer)
        except ValueError as exc:
            raise ValueError("Cookie 格式错误：引号未闭合") from exc
        for part in parts:
            name, separator, value = part.strip().partition("=")
            name = name.strip()
            low = name.lower().lstrip("$")
            if low in _ATTRIBUTES:
                if current is not None:
                    attrs = attributes.setdefault(current, {})
                    if low in {"secure", "httponly", "host_only"}:
                        attrs[low] = value.lower() not in {"false", "0"} if separator else True
                    elif separator:
                        attrs[low] = value.strip()
                continue
            if not separator or not name or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
                continue
            cookies[name] = value.strip()
            attributes.setdefault(name, {})
            current = name
    return cookies, attributes


def parse_cookie_header(raw: str) -> dict[str, str]:
    """返回不含属性的 Cookie 键值；D-03 需要作用域时用 parse_session_input。"""
    return parse_cookie_input(raw)[0]


def decode_session_timestamp(session_value: str) -> int | None:
    """读取 securecookie 的签发 Unix 秒；D-07 未验证签名，绝不据此承诺有效期。"""
    value = unquote(session_value).strip().strip('"')
    candidates = [value.encode("utf-8")]
    try:
        padded = value + "=" * (-len(value) % 4)
        candidates.append(base64.urlsafe_b64decode(padded))
    except (binascii.Error, ValueError):
        pass
    for candidate in candidates:
        first = candidate.split(b"|", 1)[0].strip()
        if b"|" in candidate and first.isdigit():
            timestamp = int(first)
            # [DECISION] 仅接受可表示的 Unix 秒，避免把随机数字 Cookie 当签发时间。
            if 0 < timestamp <= 253402300799:
                return timestamp
    return None


def parse_curl(command: str) -> SessionState:
    """从 curl 的 -H/--header/-b/--cookie 提取会话；D-03 保留 Cookie 属性。"""
    try:
        tokens = shlex.split(command.replace("\\\n", " "))
    except ValueError as exc:
        raise ValueError("curl 格式错误：引号未闭合") from exc
    cookie_lines: list[str] = []
    api_user: str | None = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        option, equal, argument = token.partition("=")
        if option in {"-H", "--header", "-b", "--cookie"}:
            if not equal:
                index += 1
                argument = tokens[index] if index < len(tokens) else ""
            if option in {"-b", "--cookie"}:
                if "=" in argument:
                    cookie_lines.append(argument)
            else:
                name, colon, value = argument.partition(":")
                if colon and name.lower() == "cookie":
                    cookie_lines.append(value.strip())
                elif colon and name.lower() in {"new-api-user", "voapi-user", "api-user"}:
                    api_user = value.strip()
        elif token.startswith("-b") and len(token) > 2 and "=" in token[2:]:
            cookie_lines.append(token[2:])
        elif token.startswith("-H") and len(token) > 2:
            name, _, value = token[2:].partition(":")
            if name.lower() == "cookie":
                cookie_lines.append(value.strip())
        index += 1
    cookies, attributes = parse_cookie_input("\n".join(cookie_lines))
    return SessionState(
        cookies=cookies,
        cookie_attributes=attributes,
        api_user=api_user or cookies.get("api_user") or cookies.get("new-api-user"),
        session_created_at=decode_session_timestamp(cookies.get("session", "")),
    )


def parse_cookie_json(raw: str) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Chrome/EditThisCookie/Cookie-Editor arrays and Playwright wrappers.

    The session contract has one value per name. Conflicting same-name scopes
    must be rejected instead of broadening one cookie or guessing which wins.
    JSON is data only: no filesystem, shell, localStorage or scripts are read.
    """
    try:
        document = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Cookie JSON 格式无效") from None
    if isinstance(document, dict) and "cookies" in document:
        document = document["cookies"]
    if isinstance(document, dict) and all(isinstance(value, str) for value in document.values()):
        document = [{"name": name, "value": value} for name, value in document.items()]
    if not isinstance(document, list) or len(document) > 256:
        raise ValueError("Cookie JSON 必须是 Cookie 数组或 cookies 包装对象")
    cookies, attributes = {}, {}
    for item in document:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("value"), str):
            raise ValueError("Cookie JSON 的 name/value 必须为字符串")
        name, value = item["name"], item["value"]
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or any(character in value for character in ("\r", "\n", ";", "\x00")):
            raise ValueError("Cookie JSON 包含非法名称或分隔符")
        attrs = {}
        for source, target in (("domain", "domain"), ("path", "path"), ("sameSite", "samesite"), ("same_site", "samesite")):
            if source in item:
                text = item[source]
                if not isinstance(text, str) or any(ord(char) < 32 or ord(char) == 127 for char in text):
                    raise ValueError("Cookie JSON 作用域字段无效")
                attrs[target] = text
        if "path" in attrs and not attrs["path"].startswith("/"):
            raise ValueError("Cookie JSON path 必须是绝对路径")
        for source, target in (("secure", "secure"), ("httpOnly", "httponly"), ("http_only", "httponly"), ("hostOnly", "host_only"), ("host_only", "host_only")):
            if source in item:
                if not isinstance(item[source], bool):
                    raise ValueError("Cookie JSON 布尔属性无效")
                attrs[target] = item[source]
        if attrs.get("domain") and "host_only" not in attrs:
            attrs["host_only"] = not attrs["domain"].startswith(".")
        for source in ("expirationDate", "expires", "expiry", "expiration_date"):
            if source in item:
                expiry = item[source]
                # Check the Unix-second range before any conversion to float:
                # a JSON integer may be too large even for math.isfinite().
                if type(expiry) not in (int, float) or not (expiry == -1 or 0 <= expiry < 253402300800):
                    raise ValueError("Cookie JSON 过期时间无效")
                if expiry >= 0:  # Playwright -1 denotes a session cookie.
                    attrs["expires"] = float(expiry)
                break
        if name in cookies and (cookies[name] != value or attributes[name] != attrs):
            raise ValueError("同名 Cookie 存在多个值或作用域，请仅导出目标站点所需 Cookie")
        cookies[name], attributes[name] = value, attrs
    return cookies, attributes


def validate_cookie_scopes(cookies: dict[str, str], attributes: dict[str, dict[str, Any]], trusted_origins: tuple[str, ...]) -> None:
    """Reject third-party/ambiguous imports before they reach encrypted storage."""
    hosts = {urlsplit(origin).hostname for origin in trusted_origins}
    for name, value in cookies.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or any(char in value for char in ("\r", "\n", ";", "\x00")):
            raise ValueError("Invalid Cookie name or value")
        attrs = attributes.get(name, {})
        domain = str(attrs.get("domain", "")).lower().lstrip(".")
        if domain:
            # A deliberately exported parent-domain cookie is allowed only if
            # that DNS parent has at least two labels and scopes a trusted host.
            # Host-only cookies must match exactly; no silent scope promotion.
            if ("." not in domain or any(char.isspace() for char in domain)
                    or not any(host == domain or (not attrs.get("host_only", False) and host and host.endswith("." + domain)) for host in hosts)):
                raise ValueError("Cookie domain does not belong to the configured site")
        if "path" in attrs and (not isinstance(attrs["path"], str) or not attrs["path"].startswith("/")
                                or any(ord(char) < 32 for char in attrs["path"])):
            raise ValueError("Invalid Cookie path")
        for key in ("secure", "host_only", "httponly"):
            if key in attrs and not isinstance(attrs[key], bool):
                raise ValueError("Invalid Cookie attribute")
        if "expires" in attrs and isinstance(attrs["expires"], (int, float)) and not math.isfinite(attrs["expires"]):
            raise ValueError("Invalid Cookie expiry")


def parse_session_input(raw: str) -> SessionState:
    """Recognize headers, cURL and common browser JSON without executing input."""
    if not isinstance(raw, str) or len(raw) > 32768:
        raise ValueError("会话导入内容无效或过大")
    if re.match(r"^\s*curl(?:\s|$)", raw, re.I):
        return parse_curl(raw)
    cookies, attributes = parse_cookie_json(raw) if raw.lstrip().startswith(("[", "{")) else parse_cookie_input(raw)
    return SessionState(
        cookies=cookies,
        cookie_attributes=attributes,
        api_user=cookies.get("api_user") or cookies.get("new-api-user"),
        session_created_at=decode_session_timestamp(cookies.get("session", "")),
    )


def redact(value: Any, secrets: Iterable[str] = ()) -> str:
    """统一打码后再截取日志；D-03/D-07 防止凭据在 snippet/错误中泄露。"""
    if isinstance(value, (Mapping, list, tuple)):
        text = json.dumps(redact_data(value), ensure_ascii=False, default=str)
    else:
        text = str(value)
    variants: set[str] = set()
    for secret in secrets:
        if secret:
            variants.update({secret, quote(secret, safe=""), json.dumps(secret, ensure_ascii=False)[1:-1]})
    for secret in sorted(variants, key=len, reverse=True):
        text = text.replace(secret, _MASK)
    text = _HEADER_SECRET.sub(lambda match: f"{match.group(1)} {_MASK}", text)
    text = _JSON_SECRET.sub(lambda match: match.group(1) + '"***"', text)
    text = _PAIR_SECRET.sub(lambda match: match.group(1) + _MASK, text)
    return _BEARER_SECRET.sub(lambda match: match.group(1) + " " + _MASK, text)


def redact_data(value: Any) -> Any:
    """递归打码敏感字段；D-07：Cookie 容器整体遮蔽。"""
    if isinstance(value, Mapping):
        return {str(key): _MASK if str(key).lower() in _SENSITIVE_KEYS else redact_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    return value


def redact_url(url: str, secrets: Iterable[str] = ()) -> str:
    """D-03/D-07：URL 中代理密码和 OAuth 查询参数均不得写入 Trace。"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port:
        host += f":{parts.port}"
    query = urlencode([(key, _MASK if key.lower() in _SENSITIVE_KEYS else redact(val, secrets)) for key, val in parse_qsl(parts.query, keep_blank_values=True)])
    return urlunsplit((parts.scheme, host, parts.path, query, ""))


def mask_sensitive(value: Any, secrets: Iterable[str] = ()) -> str:
    """兼容调用名，统一走 D-07 的 redact。"""
    return redact(value, secrets)


parse_cookie_string = parse_cookie_header
extract_curl = parse_curl
