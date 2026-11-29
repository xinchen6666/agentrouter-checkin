"""会话导入与统一脱敏；D-03 保留作用域，D-07 不回显敏感值。"""

from __future__ import annotations

import base64
import binascii
import json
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


def parse_session_input(raw: str) -> SessionState:
    """自动识别 curl 或 Cookie 头；D-03 的作用域随会话保留。"""
    if re.match(r"^\s*curl(?:\s|$)", raw, re.I):
        return parse_curl(raw)
    cookies, attributes = parse_cookie_input(raw)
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
