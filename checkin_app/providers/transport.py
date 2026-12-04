"""异步站点传输；D-03 白名单、D-06 GET 重试、D-09 主备容灾。"""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from checkin_app.providers.browser_fallback import (
    BrowserChallengeRequest, BrowserChallengeSolver, KNOWN_CHALLENGE_COOKIES,
    is_challenge_cookie, looks_like_browser_challenge, requires_human_verification,
    validate_browser_result,
)
from checkin_app.providers.session_codec import redact, redact_url
from checkin_app.providers.types import HttpTrace, SiteSpec
from checkin_app.providers.waf.acw import COOKIE_NAME, challenge_cache, looks_like_challenge, solve, solve_via_node

try:
    from curl_cffi.requests import AsyncSession
    from curl_cffi.requests.exceptions import RequestsError as CurlRequestError
except ImportError:  # pragma: no cover - 部署缺 curl 时使用已声明的 httpx。
    AsyncSession = None  # type: ignore[assignment,misc]
    CurlRequestError = httpx.TransportError  # type: ignore[assignment,misc]

DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"


class ChallengeError(RuntimeError):
    """D-03：挑战不能可靠求解，需要人工处理。"""


class UntrustedOriginError(RuntimeError):
    """D-03：请求或跳转不在站点 Origin 白名单内。"""


class WriteUncertain(TimeoutError):
    """A submitted request may have reached the server; never replay it."""


class TimeoutUnconfirmed(WriteUncertain):
    """D-06：写请求超时，服务端可能已执行，调用方必须先核验。"""


class TransportError(RuntimeError):
    """D-06/D-09：不包含凭据的传输错误。"""


@dataclass
class ScopedCookie:
    """D-03：每个 Cookie 均具有明确 host/path/secure 作用域。"""

    name: str
    value: str
    domain: str
    path: str = "/"
    secure: bool = True
    host_only: bool = True
    expires: float | None = None
    http_only: bool = False
    same_site: str | None = None


def _origin(url: str) -> str:
    """D-03：按协议、主机与端口比较 Origin，拒绝 URL 用户信息。"""
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise UntrustedOriginError("请求地址不是合法受信 HTTP Origin")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and port != (443 if parsed.scheme.lower() == "https" else 80):
        host += f":{port}"
    return f"{parsed.scheme.lower()}://{host}"


def browser_headers(base_url: str, *, api_user: str | None = None, header_name: str = "new-api-user") -> dict[str, str]:
    """浏览器样式头，D-03 的 Origin/Referer 始终对应实际访问域名。"""
    headers = {
        "User-Agent": DEFAULT_UA, "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8", "Origin": _origin(base_url),
        "Referer": f"{_origin(base_url)}/console", "X-Requested-With": "XMLHttpRequest",
        "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin",
    }
    if api_user is not None:
        headers[header_name] = str(api_user)
    return headers


class AsyncSiteClient:
    """D-03/D-06/D-09：自管 Cookie 和重定向，curl Chrome 为主、httpx 可注入。"""

    def __init__(
        self,
        site: SiteSpec,
        *,
        cookies: dict[str, str] | None = None,
        cookie_attributes: dict[str, dict[str, Any]] | None = None,
        proxy: str | None = None,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        client: Any = None,
        retries: int = 2,
        backoff: float = 1.0,
        use_httpx: bool = False,
        browser_fallback: BrowserChallengeSolver | None = None,
        browser_timeout: float = 20.0,
    ) -> None:
        self.site = site
        self.base_url = site.base_url.rstrip("/")
        self.proxy = proxy if proxy is not None else site.proxy_url
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.trusted_origins = tuple(dict.fromkeys(_origin(url) for url in site.trusted_origins))
        self.traces: list[HttpTrace] = []
        self._cookies: dict[tuple[str, str, str], ScopedCookie] = {}
        self._secrets: set[str] = set()
        self._bearer_token: str | None = None
        self._closed = False
        if isinstance(browser_timeout, bool) or not isinstance(browser_timeout, (int, float)) or not math.isfinite(browser_timeout) or not 0 < browser_timeout <= 60:
            raise ValueError("Browser WAF timeout must be between 0 and 60 seconds")
        self.browser_fallback, self.browser_timeout = browser_fallback, float(browser_timeout)
        self._browser_attempted = False
        self._browser_lock = asyncio.Lock()
        self._write_submitted = False
        self._human_challenge_seen = False
        if client is not None:
            self.client = client
            self.backend = "httpx" if isinstance(client, httpx.AsyncClient) else "curl"
        elif transport is not None or use_httpx or AsyncSession is None:
            self.client = httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, transport=transport, proxy=self.proxy,
                trust_env=False,
            )
            self.backend = "httpx"
        else:
            try:
                # D-06：必须关闭库本身的重试，所有重试由本层按 GET 语义控制。
                self.client = AsyncSession(impersonate="chrome", timeout=timeout, proxy=self.proxy, allow_redirects=False, trust_env=False, retry=0)
                self.backend = "curl"
            except TypeError:
                # [DECISION] 旧版 curl 参数不兼容时保守切换，不开启未知默认重试。
                self.client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, proxy=self.proxy, trust_env=False)
                self.backend = "httpx"
        if self.proxy:
            parsed_proxy = urlsplit(self.proxy)
            self.register_secrets([parsed_proxy.username or "", parsed_proxy.password or ""])
        if cookies:
            self.set_cookies(cookies, cookie_attributes)

    def register_secrets(self, values: Any) -> None:
        """D-07：在网络请求前登记全部凭据，用于回显脱敏。"""
        if isinstance(values, dict):
            for value in values.values():
                self.register_secrets(value)
        elif isinstance(values, (list, tuple, set)):
            for value in values:
                self.register_secrets(value)
        elif isinstance(values, str) and values:
            self._secrets.add(values)

    def safe_text(self, value: Any) -> str:
        """D-07：异常、消息与 Trace 统一调用同一脱敏实现。"""
        return redact(value, self._secrets)

    def set_bearer_token(self, token: str | None) -> None:
        """D-03/D-07：Bearer 仅在白名单内发送。"""
        self._bearer_token = token
        self.register_secrets(token)

    def _check_origin(self, url: str) -> str:
        origin = _origin(url)
        if origin not in self.trusted_origins:
            raise UntrustedOriginError("D-03：已阻止向非白名单 Origin 发出请求")
        return origin

    def set_cookies(self, cookies: dict[str, str], attributes: dict[str, dict[str, Any]] | None = None, *, origin: str | None = None) -> None:
        """D-03：显式属性不放宽；无属性的导入 Cookie 仅共享给明确主备域。"""
        attributes = attributes or {}
        self.register_secrets(cookies)
        for name, value in cookies.items():
            if any(character in name + value for character in ("\r", "\n", ";")):
                raise ValueError("Cookie 名称或值包含非法分隔符")
            attrs = attributes.get(name, {})
            domain = str(attrs.get("domain", "")).lower().lstrip(".")
            origins = [origin] if origin else list(self.trusted_origins)
            if domain:
                hosts = [urlsplit(item).hostname or "" for item in self.trusted_origins]
                if not any(host == domain or host.endswith("." + domain) for host in hosts):
                    raise UntrustedOriginError("D-03：Cookie domain 不属于站点白名单")
                origins = [next(item for item in self.trusted_origins if (urlsplit(item).hostname or "") == domain or (urlsplit(item).hostname or "").endswith("." + domain))]
            for target in origins:
                if target is None:
                    continue
                self._check_origin(target)
                host = urlsplit(target).hostname or ""
                cookie_domain = domain or host
                path = str(attrs.get("path") or "/")
                if not path.startswith("/"):
                    path = "/"
                expires: float | None = None
                try:
                    if attrs.get("max-age") is not None:
                        if isinstance(attrs["max-age"], bool):
                            raise ValueError
                        expires = time.time() + int(attrs["max-age"])
                    elif attrs.get("expires") is not None:
                        raw_expiry = attrs["expires"]
                        if isinstance(raw_expiry, bool):
                            raise ValueError
                        if isinstance(raw_expiry, (int, float)):
                            expires = None if raw_expiry == -1 else float(raw_expiry)
                        elif isinstance(raw_expiry, str):
                            expires = parsedate_to_datetime(raw_expiry).timestamp()
                        else:
                            raise ValueError
                    if expires is not None and not math.isfinite(expires):
                        raise ValueError
                except (TypeError, ValueError, OverflowError, OSError):
                    raise ValueError("Cookie 过期时间不合法") from None
                key = (name, cookie_domain, path)
                if expires is not None and expires <= time.time():
                    self._cookies.pop(key, None)
                    continue
                cookie = ScopedCookie(name, value, cookie_domain, path,
                                      bool(attrs.get("secure", urlsplit(target).scheme == "https")),
                                      bool(attrs.get("host_only", not domain)), expires,
                                      bool(attrs.get("httponly", False)), attrs.get("samesite") or None)
                self._cookies[key] = cookie

    def clear_cookies(self, *, keep_waf: bool = False) -> None:
        """D-10：清除旧认证上下文，必要时仅保留非账号 WAF Cookie。"""
        self._cookies = {key: cookie for key, cookie in self._cookies.items() if keep_waf and is_challenge_cookie(cookie.name, self.site.waf_cookie_names)}
        self._bearer_token = None
        if hasattr(self.client, "cookies"):
            self.client.cookies.clear()

    def _applicable_cookies(self, url: str) -> list[ScopedCookie]:
        parsed = urlsplit(url)
        host, path = parsed.hostname or "", parsed.path or "/"
        selected: list[ScopedCookie] = []
        for key, cookie in list(self._cookies.items()):
            if cookie.expires is not None and cookie.expires <= time.time():
                self._cookies.pop(key, None)
                continue
            domain_match = host == cookie.domain or (not cookie.host_only and host.endswith("." + cookie.domain))
            path_match = path == cookie.path or (path.startswith(cookie.path) and (cookie.path.endswith("/") or path[len(cookie.path):].startswith("/")))
            if domain_match and path_match and (not cookie.secure or parsed.scheme == "https"):
                selected.append(cookie)
        return sorted(selected, key=lambda item: len(item.path), reverse=True)

    def dump_cookies(self) -> dict[str, str]:
        """D-03：导出当前域下的会话；完整作用域由 dump_cookie_attributes 保留。"""
        selected = self._applicable_cookies(self.base_url + self.site.user_info_path)
        return {cookie.name: cookie.value for cookie in reversed(selected)}

    def dump_cookie_attributes(self) -> dict[str, dict[str, Any]]:
        """D-03：滚动会话写回时保留 scope、expires 与浏览器安全属性。"""
        attributes = {}
        for cookie in reversed(self._applicable_cookies(self.base_url + self.site.user_info_path)):
            attrs = {"domain": cookie.domain, "path": cookie.path, "secure": cookie.secure, "host_only": cookie.host_only}
            if cookie.expires is not None:
                attrs["expires"] = cookie.expires
            if cookie.http_only:
                attrs["httponly"] = True
            if cookie.same_site:
                attrs["samesite"] = cookie.same_site
            attributes[cookie.name] = attrs
        return attributes

    def _receive_cookies(self, response: Any, url: str) -> None:
        getter = getattr(response.headers, "get_list", None) or getattr(response.headers, "getlist", None)
        raw_headers = getter("set-cookie") if getter else [response.headers.get("set-cookie", "")]
        host = urlsplit(url).hostname or ""
        for raw in raw_headers:
            parsed: SimpleCookie[str] = SimpleCookie()
            try:
                parsed.load(raw)
            except CookieError:
                continue
            for name, morsel in parsed.items():
                domain = morsel["domain"].lower().lstrip(".") or host
                if host != domain and not host.endswith("." + domain):
                    continue
                path = morsel["path"] or (urlsplit(url).path.rsplit("/", 1)[0] or "/")
                expires: float | None = None
                try:
                    if morsel["max-age"]:
                        expires = time.time() + int(morsel["max-age"])
                    elif morsel["expires"]:
                        expires = parsedate_to_datetime(morsel["expires"]).timestamp()
                except (ValueError, TypeError, OverflowError):
                    continue
                self.register_secrets(morsel.value)
                key = (name, domain, path)
                if expires is not None and expires <= time.time():
                    self._cookies.pop(key, None)
                else:
                    self._cookies[key] = ScopedCookie(name, morsel.value, domain, path, bool(morsel["secure"]),
                                                     not bool(morsel["domain"]), expires,
                                                     bool(morsel["httponly"]), morsel["samesite"] or None)

    async def _send(self, method: str, url: str, *, api_user: str | None, headers: dict[str, str] | None, json: Any, data: Any, params: Any, idempotent: bool) -> Any:
        """D-03/D-06：单次网络交换，先记录脱敏 Trace，绝不在后端隐式重试。"""
        origin = self._check_origin(url)
        request_headers = browser_headers(origin, api_user=api_user, header_name=self.site.api_user_header)
        if self._bearer_token:
            request_headers["Authorization"] = f"Bearer {self._bearer_token}"
        for name, value in (headers or {}).items():
            if name.lower() in {"cookie", "host"}:
                raise ValueError("D-03：Cookie/Host 必须由受信传输层生成")
            request_headers[name] = value
            if name.lower() == "authorization":
                self.register_secrets(value.split(" ", 1)[-1])
        selected = self._applicable_cookies(url)
        if selected:
            request_headers["Cookie"] = "; ".join(f"{cookie.name}={cookie.value}" for cookie in selected)
        # D-03：禁止后端 CookieJar 添加超出本层 domain/path 筛选的隐式 Cookie。
        if hasattr(self.client, "cookies"):
            self.client.cookies.clear()
        if not idempotent:
            self._write_submitted = True
        start = time.perf_counter()
        trace = HttpTrace(method, redact_url(url, self._secrets), None, 0)
        try:
            kwargs = {"headers": request_headers, "json": json, "data": data, "params": params}
            if self.backend == "httpx":
                kwargs["follow_redirects"] = False
            else:
                kwargs["allow_redirects"] = False
                kwargs["discard_cookies"] = True
            response = await self.client.request(method, url, **kwargs)
            trace.status_code = response.status_code
            self._receive_cookies(response, url)
            trace.snippet = self.safe_text(response.text)[:240]
            return response
        except (httpx.TransportError, CurlRequestError, asyncio.TimeoutError) as exc:
            trace.note = type(exc).__name__
            if not idempotent:
                if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)) or getattr(exc, "code", None) == 28 or "timeout" in type(exc).__name__.lower():
                    raise TimeoutUnconfirmed("写请求超时，结果未确认，必须先查询流水") from None
                raise WriteUncertain("写请求传输中断，结果未确认，必须先查询流水") from None
            raise TransportError(f"请求网络错误（{type(exc).__name__}）") from None
        finally:
            trace.elapsed_ms = max(0, round((time.perf_counter() - start) * 1000))
            self.traces.append(trace)

    async def _solve_challenge(self, response: Any, url: str, *, force_node: bool = False) -> int:
        """Only an accepted follow-up response can confirm a solved challenge."""
        value, method = (None, "node-forced") if force_node else solve(response.text)
        if not value:
            value, method = await solve_via_node(response.text)
        if not value:
            raise ChallengeError(f"WAF 挑战无法求解（{method}）")
        self.set_cookies({COOKIE_NAME: value}, origin=_origin(url))
        self.traces[-1].note = method + "; candidate"
        return len(self.traces) - 1

    async def request(
        self, method: str, path: str, *, api_user: str | None = None, json: Any = None,
        data: Any = None, params: Any = None, headers: dict[str, str] | None = None,
        retries: int | None = None, backoff: float | None = None, handle_waf: bool = True,
        idempotent: bool | None = None,
    ) -> Any:
        """D-06：只有 GET 可重试/切备域/解挑战；POST 无论 429 或超时都不重发。"""
        if self._browser_lock.locked():
            raise ChallengeError("浏览器 WAF 准备期间禁止并行账户请求，请稍后人工核验")
        verb = method.upper()
        if isinstance(json, dict):
            # 登记所有字符串可以覆盖站点将用户名/密码原样写入错误页面的情况（D-07）。
            self.register_secrets(json)
        url = urljoin(self.base_url + "/", path)
        self._check_origin(url)
        # [DECISION] OAuth GET 回调也可能发奖，D-06 按写操作处理，不自动重放。
        can_retry = verb == "GET" and idempotent is not False and not urlsplit(url).path.startswith("/api/oauth/") and (not self.site.logout_api_path or urlsplit(url).path != urlsplit(self.site.logout_api_path).path)
        max_retries = self.retries if retries is None else max(0, retries)
        delay_base = self.backoff if backoff is None else backoff
        candidates = [_origin(url), *(origin for origin in self.trusted_origins if origin != _origin(url))]
        candidate_index = 0
        retry_count = 0
        redirect_count = 0
        challenge_count = 0
        challenge_trace = None
        while True:
            actual_origin = self._check_origin(url)
            host = urlsplit(url).netloc
            cached = self._cached_challenge(host) if self.site.needs_waf else None
            if cached and challenge_count == 0:
                self.set_cookies(cached, origin=actual_origin)
            try:
                response = await self._send(verb, url, api_user=api_user, headers=headers, json=json, data=data, params=params, idempotent=can_retry)
            except TransportError:
                if not can_retry:
                    raise
                if candidate_index + 1 < len(candidates):
                    candidate_index += 1
                    parts = urlsplit(url)
                    url = candidates[candidate_index] + urlunsplit(("", "", parts.path, parts.query, ""))
                    self.traces[-1].note += "; D-09 failover"
                    continue
                if retry_count >= max_retries:
                    raise
                await asyncio.sleep(delay_base * 2**retry_count)
                retry_count += 1
                continue
            self.base_url = actual_origin
            location = response.headers.get("location")
            if 300 <= response.status_code < 400 and location:
                target = urljoin(url, location)
                try:
                    self._check_origin(target)
                except UntrustedOriginError:
                    self.traces[-1].note = "D-03 blocked redirect"
                    raise
                if can_retry:
                    redirect_count += 1
                    if redirect_count > 5:
                        raise TransportError("重定向超过 5 次")
                    url = target
                    params = None
                    continue
                # [DECISION] 即使站内 307/308 也不重发写请求，交由适配器明确判定。
                return response
            if (looks_like_challenge(response.text) or looks_like_browser_challenge(response.text)) and handle_waf:
                if requires_human_verification(response.text):
                    self._human_challenge_seen = True
                    raise ChallengeError("站点要求人机验证码，请在浏览器人工处理")
                if not can_retry:
                    raise ChallengeError("D-06：写请求被 WAF 拦截，禁止自动重发")
                if challenge_count >= 2:
                    raise ChallengeError("提交 WAF Cookie 后仍被挑战拦截")
                challenge_cache.invalidate(host, self.proxy)
                if challenge_trace is not None:
                    self.traces[challenge_trace].note += "; rejected"
                challenge_trace = await self._solve_challenge(response, url, force_node=challenge_count > 0)
                challenge_count += 1
                continue
            if challenge_trace is not None and 200 <= response.status_code < 400:
                self.traces[challenge_trace].waf_solved = True
                self.traces[challenge_trace].note += "; accepted"
                got = self._cacheable_challenge(actual_origin)
                challenge_cache.put(host, self.proxy, got)
            if response.status_code == 429 and can_retry and retry_count < max_retries:
                self.traces[-1].note = "D-06 GET 429 backoff"
                await asyncio.sleep(delay_base * 2**retry_count)
                retry_count += 1
                continue
            return response

    def _cached_challenge(self, host: str) -> dict[str, str] | None:
        cached = challenge_cache.get(host, self.proxy)
        if cached is None:
            return None
        safe = {name: value for name, value in cached.items()
                if is_challenge_cookie(name, self.site.waf_cookie_names) and isinstance(value, str)
                and not any(char in value for char in ("\r", "\n", ";"))}
        if cached and not safe:
            challenge_cache.invalidate(host, self.proxy)
            return None
        return safe

    def _cacheable_challenge(self, origin: str) -> dict[str, str]:
        # A flat host/proxy cache cannot preserve /api-only paths or expiry.
        # Cache only root, non-expiring challenge cookies, and narrow domains to
        # the current host when restoring. Never widen a received Cookie scope.
        return {cookie.name: cookie.value for cookie in self._applicable_cookies(origin + "/")
                if cookie.path == "/" and cookie.expires is None
                and is_challenge_cookie(cookie.name, self.site.waf_cookie_names)}

    async def _prepare_browser_waf(self) -> dict[str, str]:
        """One opt-in public preparation attempt; never entered after a write."""
        async with self._browser_lock:
            origin = self._check_origin(self.base_url)
            if (self.browser_fallback is None or self._browser_attempted or self._write_submitted
                    or self._human_challenge_seen or urlsplit(origin).scheme != "https"):
                raise ChallengeError("浏览器 WAF 兜底未启用或不满足安全准备条件，请人工处理")
            self._browser_attempted = True
            allowed = tuple(sorted(name for name in (*KNOWN_CHALLENGE_COOKIES, *self.site.waf_cookie_names)
                                   if is_challenge_cookie(name, self.site.waf_cookie_names)))
            request = BrowserChallengeRequest(origin, allowed, self.browser_timeout, self.proxy)
            try:
                result = await asyncio.wait_for(self.browser_fallback.solve(request), self.browser_timeout)
                candidates = validate_browser_result(request, result)
            except Exception:
                # The adapter may echo a Cookie or proxy credential in errors.
                raise ChallengeError("浏览器 WAF 兜底未完成或返回结果不合法，请人工处理") from None

            # Validate with a public GET containing only challenge cookies.
            # The browser never receives the account session/Bearer/API user.
            previous, bearer = self._cookies, self._bearer_token
            self._cookies = {key: cookie for key, cookie in previous.items()
                             if is_challenge_cookie(cookie.name, self.site.waf_cookie_names)}
            self._bearer_token = None
            accepted = None
            try:
                for cookie in candidates:
                    scoped = ScopedCookie(cookie.name, cookie.value, cookie.domain.lower().lstrip("."),
                                          cookie.path, cookie.secure, cookie.host_only, cookie.expires)
                    self.register_secrets(cookie.value)
                    self._cookies[(scoped.name, scoped.domain, scoped.path)] = scoped
                response = await asyncio.wait_for(
                    self._send("GET", origin + "/", api_user=None,
                               headers={"Accept": "text/html"}, json=None, data=None,
                               params=None, idempotent=True), self.browser_timeout)
                if (not 200 <= response.status_code < 300 or looks_like_challenge(response.text)
                        or looks_like_browser_challenge(response.text)):
                    raise ChallengeError("浏览器挑战 Cookie 未被站点认可")
                accepted = {key: cookie for key, cookie in self._cookies.items()
                            if is_challenge_cookie(cookie.name, self.site.waf_cookie_names)}
                self.traces[-1].waf_solved = True
                self.traces[-1].note = "browser public GET; accepted"
            except (TransportError, ValueError, asyncio.TimeoutError):
                raise ChallengeError("浏览器 WAF 只读验证失败，请人工处理") from None
            finally:
                self._cookies, self._bearer_token = previous, bearer
                if hasattr(self.client, "cookies"):
                    self.client.cookies.clear()
            if accepted is not None:
                self._cookies.update(accepted)
            got = self._cacheable_challenge(origin)
            if got:
                challenge_cache.put(urlsplit(origin).netloc, self.proxy, got)
            else:
                challenge_cache.invalidate(urlsplit(origin).netloc, self.proxy)
            return {cookie.name: cookie.value for cookie in self._applicable_cookies(origin + "/")
                    if is_challenge_cookie(cookie.name, self.site.waf_cookie_names)}

    async def ensure_waf(self, *, force: bool = False) -> dict[str, str]:
        """D-03/D-06: prepare with GET, optional isolated browser before writes."""
        if not self.site.needs_waf and not force:
            return {}
        host = urlsplit(self.base_url).netloc
        if force:
            challenge_cache.invalidate(host, self.proxy)
        cached = self._cached_challenge(host)
        if cached is not None and not force:
            self.set_cookies(cached, origin=self.base_url)
            return cached
        try:
            response = await self.request("GET", "/", headers={"Accept": "text/html"})
            if (not 200 <= response.status_code < 300 or looks_like_challenge(response.text)
                    or looks_like_browser_challenge(response.text)):
                raise ChallengeError("WAF 准备请求未被站点认可")
        except ChallengeError:
            challenge_cache.invalidate(urlsplit(self.base_url).netloc, self.proxy)
            self._cookies = {key: cookie for key, cookie in self._cookies.items() if cookie.name != COOKIE_NAME}
            if self.browser_fallback is None:
                raise
            return await self._prepare_browser_waf()
        got = self._cacheable_challenge(self.base_url)
        challenge_cache.put(urlsplit(self.base_url).netloc, self.proxy, got)
        return got

    async def get_json(self, path: str, *, api_user: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """D-02：解析结果附带真实 HTTP 状态，适配器必须先检查状态码。"""
        return _as_json(await self.request("GET", path, api_user=api_user, **kwargs))

    async def post_json(self, path: str, *, api_user: str | None = None, json: Any = None, **kwargs: Any) -> dict[str, Any]:
        """D-06：单次 POST，无自动重发。"""
        response = await self.request("POST", path, api_user=api_user, json=json, **kwargs)
        return write_json(response)

    async def close(self) -> None:
        """释放异步连接池（D-09）。"""
        if self._closed:
            return
        self._closed = True
        closer = getattr(self.client, "aclose", None) or getattr(self.client, "close")
        result = closer()
        if inspect.isawaitable(result):
            await result

    aclose = close

    async def __aenter__(self) -> AsyncSiteClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()


def _as_json(response: Any) -> dict[str, Any]:
    """D-02：无 JSON 时绝不按正文中的 success 猜测成功。"""
    try:
        payload = response.json()
    except ValueError:
        payload = {"success": False, "message": "站点返回非 JSON 响应"}
    if not isinstance(payload, dict):
        payload = {"success": False, "message": "站点返回非对象 JSON"}
    return {**payload, "_http_status": response.status_code}


def write_json(response: Any) -> dict[str, Any]:
    """A 5xx or undecodable write response is not proof of rejection."""
    status = response.status_code
    if status >= 500 or status == 408:
        raise WriteUncertain("写请求响应异常，结果需要核验")
    payload = _as_json(response)
    if status not in {401, 403, 404, 405}:
        try:
            body = response.json()
        except ValueError:
            raise WriteUncertain("写请求响应无法解析，结果需要核验") from None
        if not isinstance(body, dict):
            raise WriteUncertain("写请求响应结构异常，结果需要核验")
    return payload
