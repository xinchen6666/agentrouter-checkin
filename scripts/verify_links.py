#!/usr/bin/env python3
"""Stage 0 connectivity and single-account probes; stdout is safe JSON only.

No credentials: GET public endpoints only. Environment credentials opt into a
single real login/sign-in unless --public-only is supplied. No write is retried.
Run from the checkout with .venv/bin/python scripts/verify_links.py.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# A direct script invocation puts scripts/, rather than the checkout, on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from checkin_app.core.services import validate_proxy_url
from checkin_app.providers.session_codec import parse_session_input, redact_url
from checkin_app.providers.transport import AsyncSiteClient, TimeoutUnconfirmed, WriteUncertain
from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.types import CredentialBundle
from checkin_app.providers.types import BUILTIN_SITES, is_already_checked
from checkin_app.providers.waf.acw import looks_like_challenge, challenge_cache, COOKIE_NAME


def _client(site, proxy, timeout, transport):
    # Injected transports must handle every request, including proxy test cases.
    client = (httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False,
                               follow_redirects=False) if transport is not None else None)
    return AsyncSiteClient(site, proxy=proxy, timeout=timeout, transport=transport,
                           client=client, retries=0)


def _error_kind(error: Exception) -> str:
    if isinstance(error, TimeoutUnconfirmed):
        return "write_timeout_unconfirmed"
    current, seen = error, set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.TimeoutException, asyncio.TimeoutError)) or getattr(current, "code", None) == 28:
            return "timeout"
        # Inspect only for classification: arbitrary exception text is never output.
        if getattr(current, "code", None) in {35, 51, 58, 60, 77, 80, 82, 83, 90, 91} or any(
            word in str(current).lower() for word in ("certificate", "ssl", "tls")
        ):
            return "tls_error"
        current = current.__cause__ or current.__context__
    return "request_failed"


def _payload(response) -> dict:
    if response is None:
        return {}
    try:
        value = response.json()
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _waf_detected(text: str) -> bool:
    low = text.lower()
    return looks_like_challenge(text) or any(marker in low for marker in (
        "cf-chl-", "cdn-cgi/challenge", "cf-turnstile", "g-recaptcha", "hcaptcha",
    ))


def _accepted(response) -> bool:
    return bool(response is not None and 200 <= response.status_code < 300
                and not _waf_detected(response.text) and _payload(response).get("success") is True)


async def _request(client, steps, phase, method, path, **kwargs):
    start = time.monotonic()
    entry = {"phase": phase, "method": method, "path": path, "status_code": None,
             "tls": "unknown", "waf_detected": False}
    try:
        response = await client.request(method, path, **kwargs)
        body = _payload(response)
        entry.update(status_code=response.status_code, tls="verified",
                     waf_detected=_waf_detected(response.text),
                     response_format="json" if body else "html" if "<html" in response.text.lower() else "other",
                     json_success=body.get("success") if isinstance(body.get("success"), bool) else None)
        return response
    except Exception as error:
        entry["error"] = _error_kind(error)
        if entry["error"] == "tls_error":
            entry["tls"] = "failed"
        entry["waf_detected"] = any(trace.waf_solved for trace in client.traces) or type(error).__name__ == "ChallengeError"
        return None
    finally:
        entry["elapsed_ms"] = max(0, round((time.monotonic() - start) * 1000))
        entry["waf_solved"] = any(trace.waf_solved for trace in client.traces)
        steps.append(entry)


def _user(response, expected=None):
    data = _payload(response).get("data")
    if not _accepted(response) or not isinstance(data, dict):
        return None
    uid = data.get("id")
    if isinstance(uid, bool) or not re.fullmatch(r"[0-9]{1,20}", str(uid)):
        return None
    quota = data.get("quota")
    try:
        if isinstance(quota, bool) or quota is None or not math.isfinite(float(quota)):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return str(uid) if expected is None or str(uid) == expected else None


def _log_evidence(response, site, now):
    """Project only numeric evidence; raw records, messages and identities stay private."""
    if not _accepted(response):
        return None, None
    data = _payload(response).get("data")
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return None, None
    found, malformed, reward = False, False, None
    timezone = ZoneInfo(site.timezone)
    for item in items:
        try:
            if not isinstance(item, dict) or isinstance(item.get("created_at"), bool):
                raise ValueError
            if int(item.get("type", 4)) != 4:
                continue
            day = datetime.fromtimestamp(float(item["created_at"]), timezone).date()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            malformed = True
            continue
        if day != now.astimezone(timezone).date():
            continue
        found = True
        try:
            quota = item.get("quota")
            value = float(quota) / site.quota_per_unit
            if not isinstance(quota, bool) and math.isfinite(value) and value > 0:
                reward = round((reward or 0) + value, 6)
        except (ValueError, TypeError, OverflowError):
            pass
    return (True if found else None if malformed else False), reward


async def _authenticated(site, proxy, timeout, transport, env, now):
    """Use the production provider contract, including logout and uncertain writes."""
    result = {"site_key": site.key, "status": "blocked", "steps": [],
              "action_accepted": False, "session_verified": False,
              "log_confirmed_today": None, "reward_confirmed": None}
    try:
        if site.key == "anyrouter":
            state = parse_session_input(env["VERIFY_ANYROUTER_COOKIE"])
            if not state.cookies.get("session"):
                result["error"] = "invalid_session_input"
                return result
            if state.api_user is not None and not re.fullmatch(r"[0-9]{1,20}", state.api_user):
                result["error"] = "invalid_user_id"
                return result
            creds = CredentialBundle("session", cookies=state.cookies, cookie_attributes=state.cookie_attributes, api_user=state.api_user)
        else:
            creds = CredentialBundle("password", username=env["VERIFY_AGENTROUTER_EMAIL"], password=env["VERIFY_AGENTROUTER_PASSWORD"])
        async with _client(replace(site, backup_urls=()), proxy, timeout, transport) as client:
            prepared = await client.request("GET", "/", headers={"Accept": "text/html"})
            if not 200 <= prepared.status_code < 300 or _waf_detected(prepared.text):
                result["error"] = "waf_or_connectivity_blocked"
                return result
            challenge_cache.put(httpx.URL(client.base_url).host, proxy,
                                {k: v for k, v in client.dump_cookies().items() if k in site.waf_cookie_names or k == COOKIE_NAME})
            provider = (AgentRouterProvider if site.kind == "agentrouter" else NewAPIProvider)(site, clock=lambda: now)
            outcome = await provider.checkin(client, creds)
            result.update(status=outcome.status.value, action_accepted=outcome.verification.action_accepted,
                          session_verified=bool(outcome.updated_session and outcome.updated_session.verified),
                          log_confirmed_today=outcome.verification.log_confirmed_today,
                          reward_confirmed=outcome.verification.reward_confirmed,
                          business_date=outcome.verification.business_date,
                          write_timeout_unconfirmed=bool(outcome.extra.get("write_timeout")),
                          write_uncertain=bool(outcome.extra.get("write_uncertain")),
                          login_checked_in=outcome.verification.login_checked_in,
                          session_cookie_received=bool(client.dump_cookies().get("session")))
            for trace in outcome.traces:
                path = httpx.URL(trace.url).path
                phase = ("logout" if path == site.logout_api_path else "login" if path == site.login_api_path
                         else "sign_in" if path == site.sign_in_path else "self" if path == site.user_info_path
                         else "log" if path == site.checkin_log_path else "session" if site.key == "anyrouter" else "prepare_waf")
                result["steps"].append({"phase": phase, "method": trace.method, "path": path,
                                        "status_code": trace.status_code, "elapsed_ms": trace.elapsed_ms,
                                        "tls": "verified" if trace.status_code is not None else "unknown",
                                        "waf_solved": trace.waf_solved, "waf_detected": "challenge" in trace.note.lower()})
        return result
    except Exception:
        result["error"] = "invalid_input_or_client_setup"
        return result


async def verify_links(*, public_only: bool = False, live: bool = False, environ: Mapping[str, str] | None = None,
                       transport: httpx.AsyncBaseTransport | None = None, timeout: float = 12,
                       now: datetime | None = None) -> dict:
    """Return a whitelist-only diagnostic report; injectable transport keeps tests offline."""
    env = os.environ if environ is None else environ
    now = now or datetime.now(UTC)
    report = {"schema_version": 1, "generated_at": now.isoformat(), "mode": "public-only",
              "proxy": {"configured": bool(env.get("VERIFY_PROXY"))}, "public": [], "authenticated": []}
    try:
        proxy = validate_proxy_url(env.get("VERIFY_PROXY"))
        if not 0 < timeout <= 120:
            raise ValueError
    except (ValueError, TypeError):
        report["error"] = "invalid_proxy_or_timeout"
        return report
    report["proxy"]["url"] = redact_url(proxy) if proxy else None
    for site in BUILTIN_SITES.values():
        for origin in site.trusted_origins:
            item = {"site_key": site.key, "origin": origin, "steps": []}
            report["public"].append(item)
            try:
                async with _client(replace(site, base_url=origin, backup_urls=()), proxy, timeout, transport) as client:
                    for phase, path in (("homepage", "/"), ("status", "/api/status"), ("anonymous_self", site.user_info_path)):
                        await _request(client, item["steps"], phase, "GET", path, handle_waf=False)
                        client.clear_cookies()
            except Exception:
                item["error"] = "client_setup_failed"
            item["reachable"] = any(step["status_code"] is not None for step in item["steps"])
    configured = {"agentrouter": bool(env.get("VERIFY_AGENTROUTER_EMAIL") and env.get("VERIFY_AGENTROUTER_PASSWORD")),
                  "anyrouter": bool(env.get("VERIFY_ANYROUTER_COOKIE"))}
    for key, ready in configured.items():
        if public_only or not live or not ready:
            report["authenticated"].append({"site_key": key, "status": "skipped",
                                            "reason": "public_only" if public_only or not live else "credentials_missing"})
            continue
        report["mode"] = "with-credentials"
        report["authenticated"].append(await _authenticated(BUILTIN_SITES[key], proxy, timeout, transport, env, now))
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-only", action="store_true", help="仅探测公共 GET，即使环境中有凭据也不登录或签到")
    parser.add_argument("--live", action="store_true", help="显式允许使用环境中的合成或真实凭据执行一次登录/签到")
    parser.add_argument("--timeout", type=float, default=12, help="单请求超时秒数（默认 12，最大 120）")
    args = parser.parse_args(argv)
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        try:
            report = asyncio.run(verify_links(public_only=args.public_only, live=args.live, timeout=args.timeout))
        except KeyboardInterrupt:
            report = {"error": "interrupted"}
        except Exception:
            report = {"error": "probe_failed"}
    finally:
        logging.disable(previous_logging)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    if report.get("error"):
        return 2
    failures = any(not item["reachable"] for item in report["public"])
    failures |= any(item["status"] not in {"skipped", "success", "already"} for item in report["authenticated"])
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
