"""Opt-in contract for isolated browser WAF preparation, never account actions.

No browser dependency is imported or installed. The trusted application may
inject an async adapter; its process/egress sandbox is part of that adapter's
contract, not supplied by Python's type system. See docs/WAF_FALLBACK.md.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from checkin_app.providers.waf.acw import COOKIE_NAME

KNOWN_CHALLENGE_COOKIES = frozenset({
    "acw_tc", "cdn_sec_tc", COOKIE_NAME, "cf_clearance", "__cf_bm", "__cflb",
    "__jsluid_s", "__jsluid_h", "__jsl_clearance", "__jsl_clearance_s",
})
_AUTH_COOKIES = frozenset({
    "session", "token", "access_token", "refresh_token", "id_token", "auth_token",
    "authorization", "jwt", "__agwt_rt", "user", "user_session", "github_session",
    "csrf", "csrf_token", "xsrf-token", "remember_me", "remember_token",
})
_COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def is_challenge_cookie(name: str, configured=()) -> bool:
    """Explicit challenge allowlist, with authentication names always denied."""
    if not isinstance(name, str) or not _COOKIE_NAME.fullmatch(name):
        return False
    low = name.lower()
    if low in _AUTH_COOKIES or "session" in low or low.startswith(("auth_", "access_", "refresh_", "csrf", "xsrf")):
        return False
    return low in {item.lower() for item in (*KNOWN_CHALLENGE_COOKIES, *configured) if isinstance(item, str)}


def requires_human_verification(body: str) -> bool:
    low = (body or "").lower()
    return "<" in low and any(marker in low for marker in (
        "cf-turnstile", "challenges.cloudflare.com/turnstile", "g-recaptcha",
        "hcaptcha.com", "h-captcha", "nc-container", "id=\"nocaptcha\"", "id='nocaptcha'",
    ))


def looks_like_browser_challenge(body: str) -> bool:
    low = (body or "").lower()
    if "<" not in low:
        return False
    return requires_human_verification(body) or any(marker in low for marker in (
        "/cdn-cgi/challenge-platform/", "cf-chl-", "just a moment", "aliyunwaf",
        "verify you are human", "请进行验证", "访问受限",
    ))


@dataclass(frozen=True)
class BrowserChallengeRequest:
    """Only a public HTTPS root and one proxy; no cookies, headers or secrets."""
    origin: str
    allowed_cookie_names: tuple[str, ...]
    timeout_seconds: float
    proxy_url: str | None = field(default=None, repr=False)

    @property
    def url(self) -> str:
        return self.origin + "/"


@dataclass(frozen=True)
class BrowserChallengeCookie:
    name: str
    value: str = field(repr=False)
    domain: str
    path: str = "/"
    secure: bool = True
    host_only: bool = True
    expires: float | None = None


@dataclass(frozen=True)
class BrowserChallengeResult:
    origin: str
    cookies: tuple[BrowserChallengeCookie, ...] = field(default_factory=tuple, repr=False)
    human_required: bool = False


class BrowserChallengeSolver(Protocol):
    async def solve(self, request: BrowserChallengeRequest) -> BrowserChallengeResult:
        """Use an ephemeral isolated profile, only public GET, bounded cleanup.

        Refuse CAPTCHA, login, OAuth, POST, external redirects/subresources and
        downloads. Use the requested proxy only, TLS verification, no ambient
        environment, no DB/master key/credential access, no shared profile.
        """
        ...


def validate_browser_result(request: BrowserChallengeRequest, result: BrowserChallengeResult) -> tuple[BrowserChallengeCookie, ...]:
    """Validate all output before adding any cookie; diagnostics never echo it."""
    if not isinstance(result, BrowserChallengeResult) or result.origin != request.origin or result.human_required is not False:
        raise ValueError("Browser challenge result is not usable")
    parsed = urlsplit(request.origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Browser challenge requires a public HTTPS origin")
    if not isinstance(result.cookies, tuple) or not 1 <= len(result.cookies) <= 16:
        raise ValueError("Browser challenge cookie set is invalid")
    total = 0
    names: set[tuple[str, str]] = set()
    for cookie in result.cookies:
        if not isinstance(cookie, BrowserChallengeCookie) or cookie.name not in request.allowed_cookie_names or not is_challenge_cookie(cookie.name, request.allowed_cookie_names):
            raise ValueError("Browser returned a non-challenge cookie")
        if not isinstance(cookie.value, str) or not 1 <= len(cookie.value) <= 8192 or any(ord(char) < 32 or ord(char) == 127 or char == ";" for char in cookie.value):
            raise ValueError("Browser cookie value is invalid")
        if not isinstance(cookie.domain, str) or cookie.domain.lower().lstrip(".") != parsed.hostname.lower():
            raise ValueError("Browser cookie domain is not the requested host")
        if not isinstance(cookie.path, str) or not cookie.path.startswith("/") or any(ord(char) < 32 or ord(char) == 127 for char in cookie.path):
            raise ValueError("Browser cookie path is invalid")
        if cookie.secure is not True or not isinstance(cookie.host_only, bool):
            raise ValueError("Browser cookie security attributes are invalid")
        if cookie.expires is not None and (isinstance(cookie.expires, bool) or not isinstance(cookie.expires, (float, int)) or not math.isfinite(cookie.expires) or cookie.expires <= time.time()):
            raise ValueError("Browser cookie has expired")
        key = (cookie.name, cookie.path)
        if key in names:
            raise ValueError("Browser returned duplicate cookies")
        names.add(key)
        total += len(cookie.name) + len(cookie.value) + len(cookie.domain) + len(cookie.path)
        if total > 32768:
            raise ValueError("Browser cookie output is too large")
    return result.cookies
