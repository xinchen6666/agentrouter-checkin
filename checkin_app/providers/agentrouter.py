"""AgentRouter 邮箱登录签到；D-01/D-05/D-06/D-10/D-11 核验链路。"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.transport import AsyncSiteClient, ChallengeError, TimeoutUnconfirmed, TransportError, UntrustedOriginError, WriteUncertain, write_json
from checkin_app.providers.types import BalanceSnapshot, CheckinOutcome, CheckinStatus, CredentialBundle, SessionState, SiteSpec, VerificationEvidence


class AgentRouterProvider(NewAPIProvider):
    """D-10：有旧会话先退出，再用干净上下文邮箱登录触发每日额度。"""

    # This wording is present in the recorded upstream examples. A generic
    # recharge/invitation/consumption record is deliberately not a check-in.
    _DAILY_REWARD = re.compile(r"^每日签到成功[，,]\s*增加额度\s*[＄$](\d+(?:\.\d+)?)\s*额度[。.!]?$", re.I)
    _PAGE_SIZE = 100
    _MAX_FALLBACK_PAGES = 3

    def __init__(self, site: SiteSpec, *, clock=None, max_pages: int = _MAX_FALLBACK_PAGES) -> None:
        if type(max_pages) is not int or not 1 <= max_pages <= self._MAX_FALLBACK_PAGES:
            raise ValueError("max_pages must be an integer between 1 and 3")
        super().__init__(site, clock=clock)
        self.max_pages = max_pages

    async def balance_before_login(self, client: AsyncSiteClient, *, api_user: str | None) -> tuple[BalanceSnapshot | None, str | None]:
        """Best-effort old-session read; an identity mismatch is never ignored."""
        body = await client.get_json(self.site.user_info_path, api_user=api_user)
        if body["_http_status"] in {401, 403}:
            return None, None  # stale session can be replaced by a fresh login
        if not 200 <= body["_http_status"] < 300 or body.get("success") is not True:
            raise TransportError("旧会话余额暂不可读取")
        data = body.get("data")
        if not isinstance(data, dict) or data.get("id") is None or isinstance(data.get("id"), bool):
            raise TransportError("旧会话身份无法确认")
        uid = str(data["id"])
        if api_user is not None and uid != str(api_user):
            raise PermissionError("旧会话用户 ID 与绑定账号不匹配，请人工检查")
        try:
            if data.get("quota") is None or isinstance(data.get("quota"), bool) or isinstance(data.get("used_quota"), bool) or self.site.quota_per_unit <= 0:
                raise ValueError
            quota, used = int(data["quota"]), int(data.get("used_quota") or 0)
        except (TypeError, ValueError, OverflowError):
            raise TransportError("旧会话额度字段不合法") from None
        return BalanceSnapshot(round(quota / self.site.quota_per_unit, 6), round(used / self.site.quota_per_unit, 6), quota, used), uid

    def _ledger_items(self, body: dict) -> list | None:
        if not 200 <= body["_http_status"] < 300 or body.get("success") is not True:
            return None
        data = body.get("data")
        items = data.get("items") if isinstance(data, dict) else data
        return items[:100] if isinstance(items, list) else None

    def _ledger_evidence(self, items: list, *, today, filtered: bool, api_user: str | None) -> tuple[bool | None, float | None]:
        found, malformed, unknown_reward = False, False, False
        reward: float | None = None
        seen: set[tuple] = set()
        for item in items:
            if not isinstance(item, dict):
                malformed = True
                continue
            content = item.get("content")
            match = self._DAILY_REWARD.fullmatch(content.strip()) if isinstance(content, str) else None
            try:
                kind = item.get("type", 4 if filtered else -1)
                if isinstance(kind, bool) or not isinstance(kind, (int, str)):
                    raise ValueError
                is_type4 = int(kind) == 4
                stamp = item.get("created_at")
                if stamp is None or isinstance(stamp, bool) or not math.isfinite(float(stamp)):
                    raise ValueError
                day = datetime.fromtimestamp(float(stamp), ZoneInfo(self.site.timezone)).date()
            except (TypeError, ValueError, OverflowError, OSError):
                malformed = True
                continue
            # Outside the type=4 query, only the exact daily award wording proves
            # the business event. Do not treat unrelated system logs as rewards.
            if (filtered and not is_type4) or (not filtered and not match) or day != today:
                continue
            if item.get("user_id") is not None and api_user is not None and str(item["user_id"]) != str(api_user):
                malformed = True
                continue
            fingerprint = (str(item.get("id")), float(stamp), str(item.get("type")), str(content), str(item.get("quota")))
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            found = True
            self.last_log_date = day.isoformat()
            self.last_log_source = "ledger_type4" if filtered else "ledger_daily_checkin_content"
            amount = None
            raw = item.get("quota")
            if raw is not None and not isinstance(raw, bool):
                try:
                    unit = self.site.quota_per_unit
                    raw_value = float(raw)
                    if isinstance(unit, bool) or not math.isfinite(unit) or unit <= 0 or not math.isfinite(raw_value) or raw_value < 0:
                        raise ValueError
                    value = raw_value / unit
                    if math.isfinite(value) and value >= 0:
                        amount = value
                        self.last_reward_source = "ledger_quota"
                except (TypeError, ValueError, OverflowError, ZeroDivisionError):
                    pass
            # AgentRouter emits daily-award system logs with quota=0 as a
            # placeholder while the exact award text carries the USD amount.
            # Only a valid zero (or absent quota) allows this fallback; invalid
            # quota fields remain unknown and positive quota keeps precedence.
            if match and (raw is None or amount == 0):
                value = float(match.group(1))
                if math.isfinite(value) and value >= 0:
                    amount = value
                    self.last_reward_source = "ledger_content_usd"
                else:
                    amount = None
            if amount is not None:
                total = (reward or 0) + amount
                if math.isfinite(total):
                    reward = round(total, 6)
                else:
                    unknown_reward = True
            else:
                unknown_reward = True
        if unknown_reward:
            self.last_reward_source = None
        return (True if found else None if malformed else False), None if unknown_reward else reward

    def _inspect_fallback_page(
        self,
        items: list,
        *,
        today,
        timezone: ZoneInfo,
        prev_oldest_stamp: float | None,
        seen_pages: set[tuple],
    ) -> tuple[bool, bool, float | None]:
        """Inspect a non-matching type=0 page and decide whether next page is safe.

        Returns (can_continue, exhausted, oldest_stamp):
        - can_continue: True only when full page (100 rows), every row has a valid
          monotonically non-increasing timestamp (within page and vs previous page),
          the page is not a duplicate of an earlier page, and oldest_day >= today.
        - exhausted: True only when the page is valid/ordered and proves today's
          window is finished (short page or oldest_day < today).
        """
        if not items:
            return False, True, prev_oldest_stamp
        stamps: list[float] = []
        days = []
        fingerprints = []
        for item in items:
            if not isinstance(item, dict):
                return False, False, None
            stamp = item.get("created_at")
            if stamp is None or isinstance(stamp, bool):
                return False, False, None
            try:
                numeric = float(stamp)
                if not math.isfinite(numeric):
                    return False, False, None
                day = datetime.fromtimestamp(numeric, timezone).date()
            except (TypeError, ValueError, OverflowError, OSError):
                return False, False, None
            stamps.append(numeric)
            days.append(day)
            fingerprints.append((
                str(item.get("id")), numeric, str(item.get("type")),
                str(item.get("content")), str(item.get("quota")), str(item.get("user_id")),
            ))
        page_fingerprint = tuple(fingerprints)
        if page_fingerprint in seen_pages:
            return False, False, None
        seen_pages.add(page_fingerprint)
        if prev_oldest_stamp is not None and stamps[0] > prev_oldest_stamp:
            return False, False, None
        for index in range(1, len(stamps)):
            if stamps[index] > stamps[index - 1]:
                return False, False, None
        if len(items) < self._PAGE_SIZE:
            return False, True, stamps[-1]
        if days[-1] < today:
            return False, True, stamps[-1]
        return True, False, stamps[-1]

    async def checkin_log_evidence(self, client: AsyncSiteClient, *, api_user: str | None, now: datetime | None = None) -> tuple[bool | None, float | None]:
        """Type=4 first, then bounded read-only daily-award content fallback (<= max_pages).

        checked_in is a login-side signal, not proof that an amount is zero or
        that today's ledger exists. A missing quota remains an unknown amount.
        """
        self.last_log_date = self.last_log_source = self.last_reward_source = None
        if not self.site.checkin_log_path:
            return None, None
        timezone = ZoneInfo(self.site.timezone)
        today = (now or self.clock()).astimezone(timezone).date()
        path = self.site.checkin_log_path
        separator = "&" if "?" in path else "?"

        async def fetch_items(filtered: bool, page: int) -> list | None:
            params = {"type": 4 if filtered else 0, "p": page, "page_size": self._PAGE_SIZE}
            try:
                return self._ledger_items(await client.get_json(path + separator + urlencode(params), api_user=api_user))
            except (TransportError, ChallengeError, UntrustedOriginError):
                return None

        primary_items = await fetch_items(True, 1)
        if primary_items is None:
            primary: tuple[bool | None, float | None] = (None, None)
        else:
            primary = self._ledger_evidence(primary_items, today=today, filtered=True, api_user=api_user)
        if primary[0] is True:
            return primary

        seen_pages: set[tuple] = set()
        prev_oldest_stamp: float | None = None
        fallback_exhausted = False
        for page in range(1, self.max_pages + 1):
            items = await fetch_items(False, page)
            if items is None:
                fallback_exhausted = False
                break
            evidence = self._ledger_evidence(items, today=today, filtered=False, api_user=api_user)
            if evidence[0] is True:
                return evidence
            if evidence[0] is None:
                fallback_exhausted = False
                break
            can_continue, exhausted, prev_oldest_stamp = self._inspect_fallback_page(
                items,
                today=today,
                timezone=timezone,
                prev_oldest_stamp=prev_oldest_stamp,
                seen_pages=seen_pages,
            )
            if exhausted:
                fallback_exhausted = True
                break
            if not can_continue:
                fallback_exhausted = False
                break
            if page >= self.max_pages:
                fallback_exhausted = False
                break
        return (False if primary[0] is False and fallback_exhausted else None), None

    async def logout(self, client: AsyncSiteClient, *, api_user: str | None) -> None:
        """GET by default; only a definite route rejection permits POST fallback."""
        if not self.site.logout_api_path:
            raise PermissionError("站点未配置退出接口，请更新站点配置或会话")
        method = self.site.logout_method
        response = await client.request(method, self.site.logout_api_path, api_user=api_user,
                                        idempotent=False, handle_waf=False)
        if method == "GET" and response.status_code in {404, 405}:
            response = await client.request("POST", self.site.logout_api_path, api_user=api_user,
                                            idempotent=False, handle_waf=False)
        body = write_json(response)
        status = body["_http_status"]
        if status in {401, 403}:
            return
        if not 200 <= status < 300 or body.get("success") is not True:
            raise TransportError(f"旧会话退出未成功（HTTP {status}）")

    async def login_password(self, client: AsyncSiteClient, creds: CredentialBundle) -> dict[str, Any]:
        """D-06/D-10：邮箱密码登录只提交一次，返回 checked_in 原始布尔证据。"""
        if not creds.username or not creds.password:
            raise PermissionError("邮箱密码登录需要 username 和 password，请更新凭据")
        body = await client.post_json(self.site.login_api_path, json={"username": creds.username, "password": creds.password})
        status = body["_http_status"]
        if status in {401, 403}:
            raise PermissionError("邮箱密码已失效，请更新凭据")
        if not 200 <= status < 300:
            raise TransportError(f"邮箱登录失败（HTTP {status}）")
        if body.get("success") is not True:
            message = client.safe_text(body.get("message") or body.get("msg") or "邮箱或密码错误")
            if any(word in message.lower() for word in ("密码", "password", "credential", "验证码", "captcha", "滑块", "turnstile", "用户不存在")):
                raise PermissionError(f"邮箱登录失败：{message}")
            raise TransportError(f"邮箱登录未成功：{message}")
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    async def checkin(self, client: AsyncSiteClient, creds: CredentialBundle, session: SessionState | None = None) -> CheckinOutcome:
        """D-01/D-05/D-06/D-10/D-11：退出→登录→合法余额→站点今日流水。"""
        client.register_secrets([creds.password, creds.username, creds.access_token, creds.github_session, creds.cookies])
        if session:
            client.set_cookies(session.cookies, session.cookie_attributes)
        if creds.cookies:
            client.set_cookies(creds.cookies, creds.cookie_attributes)
        evidence = VerificationEvidence()
        extra: dict[str, Any] = {"auth_type": creds.auth_type}
        before: BalanceSnapshot | None = None
        after: BalanceSnapshot | None = None
        verified_session: SessionState | None = None
        api_user = (session.api_user if session else None) or creds.api_user
        phase = "prepare"
        result_status, message = CheckinStatus.FAILED, "签到尚未提交"
        try:
            if creds.auth_type == "password":
                if not creds.username or not creds.password:
                    raise PermissionError("缺少邮箱或密码，请更新凭据")
                if client.dump_cookies().get("session"):
                    phase = "balance_before"
                    try:
                        before, uid = await self.balance_before_login(client, api_user=api_user)
                        api_user = api_user or uid
                        if before is None:
                            extra["balance_before_error"] = "旧会话已过期，缺少签到前实时余额"
                    except (TransportError, ChallengeError):
                        # Optional reference data must not block a fresh login.
                        # PermissionError (identity mismatch) is deliberately not
                        # swallowed, and a rejected origin remains fail-closed.
                        extra["balance_before_error"] = "签到前实时余额暂不可读取"
                    phase = "logout"
                    await self.logout(client, api_user=api_user)
                    extra["logged_out"] = True
                client.clear_cookies(keep_waf=True)
                await client.ensure_waf()
                # D-10：首页可能下发匿名 session，登录仍必须使用无旧认证的上下文。
                client.clear_cookies(keep_waf=True)
                phase = "login"
                data = await self.login_password(client, creds)
                evidence.action_accepted = True
                checked_in = data.get("checked_in")
                evidence.login_checked_in = checked_in if isinstance(checked_in, bool) else None
                extra["login_checked_in"] = evidence.login_checked_in
                uid = str(data["id"]) if data.get("id") is not None else None
                if api_user is not None and uid is not None and str(api_user) != uid:
                    raise PermissionError("登录返回的用户 ID 与绑定账号不匹配")
                api_user = uid or api_user
            elif creds.auth_type in {"session", "access_token"}:
                # [DECISION] Session/Token 只读验证，不把旧会话当作重新登录签到动作。
                extra["read_only"] = True
                if creds.auth_type == "access_token":
                    if not creds.access_token:
                        raise PermissionError("缺少访问令牌，请更新凭据")
                    client.set_bearer_token(creds.access_token)
                await client.ensure_waf()
            else:
                # [DECISION] 首版邮箱主路径不向第三方转发本站 Cookie，OAuth 由人工换绑。
                raise PermissionError("请使用邮箱密码，或在浏览器登录后导入本站 Session")
            phase = "verify"
            try:
                after, uid = await self.fetch_balance(client, api_user=api_user)
                api_user = api_user or uid
                verified_session = self.session_state(client, api_user, verified=True)
                if evidence.action_accepted and after.raw_quota == 0:
                    # D-11：官方确认的展示故障只允许一次延迟重读，不能判失败。
                    extra["zero_quota_rechecked"] = True
                    await asyncio.sleep(3)
                    after, uid = await self.fetch_balance(client, api_user=api_user)
                    verified_session = self.session_state(client, api_user, verified=True)
                    if after.raw_quota == 0:
                        extra["zero_quota_unresolved"] = True
            except PermissionError:
                raise
            except (TransportError, ChallengeError, UntrustedOriginError):
                extra["balance_error"] = "登录后余额无法确认"
            log_ok, confirmed_reward = await self.checkin_log_evidence(client, api_user=api_user)
            evidence.log_confirmed_today = log_ok
            evidence.reward_confirmed = confirmed_reward
            evidence.business_date = self.last_log_date
            evidence.date_source = "ledger_created_at" if self.last_log_date else None
            extra["ledger_source"] = self.last_log_source
            extra["reward_source"] = self.last_reward_source
            if extra.get("read_only"):
                before = after
                result_status = CheckinStatus.ALREADY if log_ok is True else CheckinStatus.UNVERIFIED
                message = "已确认今日签到流水（会话只读核验）" if log_ok is True else "会话有效，但未确认今日签到，请使用邮箱密码重登"
            elif log_ok is True:
                # Ledger confirmation does not depend on the balance endpoint or
                # on a login flag. Missing amounts are unknown, never zero.
                result_status, message = CheckinStatus.SUCCESS, "邮箱重登完成，已确认今日签到流水"
                if extra.get("zero_quota_unresolved") or after is None or extra.get("balance_error"):
                    message += "；余额展示异常或暂未确认，奖励以流水证据为准"
            elif extra.get("zero_quota_unresolved") or after is None or extra.get("balance_error"):
                result_status, message = CheckinStatus.UNVERIFIED, "登录已受理，余额展示异常且尚未确认今日签到流水"
            else:
                result_status, message = CheckinStatus.UNVERIFIED, "邮箱重登已受理，尚未确认今日签到流水；登录标志不代表奖励已核验"
        except WriteUncertain as exc:
            extra["write_timeout"] = isinstance(exc, TimeoutUnconfirmed)
            extra["write_uncertain"] = True
            evidence.write_uncertain = True
            extra["timeout_phase"] = phase
            # D-06：先查流水，绝不自动再登录或补发 POST。
            evidence.log_confirmed_today, evidence.reward_confirmed = await self.checkin_log_evidence(client, api_user=api_user)
            evidence.business_date = self.last_log_date
            evidence.date_source = "ledger_created_at" if self.last_log_date else None
            extra["ledger_source"] = self.last_log_source
            extra["reward_source"] = self.last_reward_source
            if phase == "login" and evidence.log_confirmed_today is True:
                result_status, message = CheckinStatus.ALREADY, "登录超时后核验确认今日已有签到流水"
            else:
                result_status, message = CheckinStatus.UNVERIFIED, "写请求超时，结果未确认，已停止自动重试"
        except PermissionError as exc:
            result_status, message = CheckinStatus.MANUAL_REQUIRED, client.safe_text(str(exc))
        except ChallengeError as exc:
            result_status, message = CheckinStatus.MANUAL_REQUIRED, client.safe_text(str(exc))
        except (TransportError, UntrustedOriginError) as exc:
            result_status, message = CheckinStatus.FAILED, client.safe_text(str(exc))
        delta, usage = 0.0, 0.0
        if before is not None and after is not None:
            delta, usage, net = after.delta(before)
            evidence.balance_delta = delta
            extra["balance_net_delta"] = net
        return CheckinOutcome(result_status, client.safe_text(message), domain_used=client.base_url, balance_before=before, balance_after=after, balance_delta=delta, usage=usage, updated_session=verified_session, verification=evidence, traces=list(client.traces), extra=extra)
