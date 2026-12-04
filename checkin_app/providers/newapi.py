"""NewAPI/AnyRouter 异步适配器；D-01/D-02/D-05/D-06 保守核验。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from checkin_app.providers.session_codec import decode_session_timestamp
from checkin_app.providers.transport import AsyncSiteClient, ChallengeError, TimeoutUnconfirmed, TransportError, UntrustedOriginError, WriteUncertain, write_json
from checkin_app.providers.types import BalanceSnapshot, CheckinOutcome, CheckinStatus, CredentialBundle, SessionState, SiteSpec, VerificationEvidence, is_already_checked
from checkin_app.providers.waf.acw import looks_like_challenge


class NewAPIProvider:
    """D-02：显式签到接口按 HTTP+JSON 判定，D-05 余额只记独立证据。"""

    def __init__(self, site: SiteSpec, *, clock=None) -> None:
        self.site = site
        self.clock = clock or (lambda: datetime.now(ZoneInfo(self.site.timezone)))
        self.last_log_date: str | None = None

    async def login(self, client: AsyncSiteClient, creds: CredentialBundle) -> SessionState:
        """D-06/D-07：密码登录只发一次，错误信息统一脱敏。"""
        if not creds.username or not creds.password:
            raise PermissionError("缺少用户名或密码，请更新凭据")
        body = await client.post_json(self.site.login_api_path, json={"username": creds.username, "password": creds.password})
        status = body["_http_status"]
        if status in {401, 403}:
            raise PermissionError("登录凭据失效，请更新凭据")
        if not 200 <= status < 300:
            raise TransportError(f"登录失败（HTTP {status}）")
        if body.get("success") is not True:
            message = client.safe_text(body.get("message") or body.get("msg") or "用户名或密码错误")
            low = message.lower()
            if any(word in low for word in ("密码", "password", "credential", "验证码", "captcha", "turnstile", "滑块", "用户不存在")):
                raise PermissionError(f"登录失败：{message}")
            raise TransportError(f"登录失败：{message}")
        data = body.get("data")
        api_user = str(data["id"]) if isinstance(data, dict) and data.get("id") is not None else None
        return SessionState(cookies=client.dump_cookies(), api_user=api_user, cookie_attributes=client.dump_cookie_attributes())

    async def fetch_balance(self, client: AsyncSiteClient, *, api_user: str | None = None) -> tuple[BalanceSnapshot, str | None]:
        """D-05/D-11：读取合法余额快照；缺 quota 与非数值都不能当作 0。"""
        body = await client.get_json(self.site.user_info_path, api_user=api_user)
        status = body["_http_status"]
        if status in {401, 403}:
            raise PermissionError("会话已失效，请重新登录或更新凭据")
        if not 200 <= status < 300 or body.get("success") is not True:
            raise TransportError(f"用户信息读取失败（HTTP {status}）")
        data = body.get("data")
        if not isinstance(data, dict) or data.get("quota") is None or data.get("id") is None:
            raise TransportError("用户信息缺少 quota/id 字段，无法确认会话")
        try:
            quota, used = int(data["quota"]), int(data.get("used_quota") or 0)
            if isinstance(data["quota"], bool) or isinstance(data.get("used_quota"), bool) or self.site.quota_per_unit <= 0:
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise TransportError("用户信息额度字段不合法") from None
        uid = str(data["id"])
        if api_user is not None and uid != str(api_user):
            raise PermissionError("会话用户 ID 与绑定账号不匹配，请人工检查")
        unit = self.site.quota_per_unit
        return BalanceSnapshot(round(quota / unit, 6), round(used / unit, 6), quota, used), uid

    def session_state(self, client: AsyncSiteClient, api_user: str | None, *, verified: bool) -> SessionState:
        """D-03：只有 self 校验通过才返回可安全写回的会话快照。"""
        cookies = client.dump_cookies()
        return SessionState(cookies=cookies, api_user=api_user, verified=verified, session_created_at=decode_session_timestamp(cookies.get("session", "")), cookie_attributes=client.dump_cookie_attributes())

    async def checkin_log_evidence(self, client: AsyncSiteClient, *, api_user: str | None, now: datetime | None = None) -> tuple[bool | None, float | None]:
        """D-01/D-05：按站点时区筛选当日 type=4，奖励仅从明确流水 quota 读取。"""
        self.last_log_date = None
        if not self.site.checkin_log_path:
            return None, None
        timezone = ZoneInfo(self.site.timezone)
        today = (now or self.clock()).astimezone(timezone).date()
        path = self.site.checkin_log_path
        path += ("&" if "?" in path else "?") + urlencode({"type": 4, "p": 1, "page_size": 100})
        try:
            body = await client.get_json(path, api_user=api_user)
        except (TransportError, TimeoutUnconfirmed, ChallengeError, UntrustedOriginError):
            return None, None
        if not 200 <= body["_http_status"] < 300 or body.get("success") is not True:
            return None, None
        data = body.get("data")
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return None, None
        found = False
        malformed = False
        unknown_reward = False
        reward: float | None = None
        seen: set[tuple] = set()
        for item in items:
            if not isinstance(item, dict):
                malformed = True
                continue
            try:
                kind = item.get("type", 4)
                if isinstance(kind, bool) or not isinstance(kind, (int, str)):
                    raise ValueError
                if int(kind) != 4:
                    continue
                timestamp = item.get("created_at")
                if timestamp is None or isinstance(timestamp, bool) or not math.isfinite(float(timestamp)):
                    raise ValueError
                day = datetime.fromtimestamp(float(timestamp), timezone).date()
            except (ValueError, TypeError, OverflowError, OSError):
                malformed = True
                continue
            if day != today:
                continue
            if item.get("user_id") is not None and api_user is not None and str(item["user_id"]) != str(api_user):
                malformed = True
                continue
            fingerprint = (str(item.get("id")), float(timestamp), str(item.get("type")), str(item.get("content")), str(item.get("quota")))
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            found = True
            self.last_log_date = day.isoformat()
            value = item.get("quota")
            amount: float | None = None
            if value is not None and not isinstance(value, bool):
                try:
                    unit = self.site.quota_per_unit
                    raw_value = float(value)
                    if isinstance(unit, bool) or not math.isfinite(unit) or unit <= 0 or not math.isfinite(raw_value) or raw_value < 0:
                        raise ValueError
                    confirmed = raw_value / unit
                    if math.isfinite(confirmed) and confirmed >= 0:
                        amount = confirmed
                except (ValueError, TypeError, OverflowError, ZeroDivisionError):
                    pass
            if amount is not None:
                total = (reward or 0.0) + amount
                if math.isfinite(total):
                    reward = round(total, 6)
                else:
                    unknown_reward = True
            else:
                unknown_reward = True
        # [DECISION] 畸形流水不能证明今日无记录，保留未知态；缺失/非法额度保持未知，不伪造零。
        return (True if found else None if malformed else False), None if unknown_reward else reward

    async def checkin_log_today(self, client: AsyncSiteClient, *, api_user: str | None, now: datetime | None = None) -> bool | None:
        """D-01：对外保留今日流水布尔查询接口。"""
        return (await self.checkin_log_evidence(client, api_user=api_user, now=now))[0]

    async def sign_in(self, client: AsyncSiteClient, *, api_user: str | None = None) -> tuple[CheckinStatus, str, int]:
        """D-02：先检查 2xx，再判断 JSON；已签到关键词优先映射 ALREADY。"""
        if not self.site.sign_in_path:
            raise TransportError("该站点不提供显式签到接口")
        response = await client.request("POST", self.site.sign_in_path, api_user=api_user, handle_waf=False)
        status = response.status_code
        if status in {401, 403}:
            return CheckinStatus.MANUAL_REQUIRED, "签到凭据失效，请更新凭据", status
        if status >= 500 or status == 408:
            return CheckinStatus.UNVERIFIED, "签到请求响应异常，结果需要核验", status
        if not 200 <= status < 300:
            return CheckinStatus.FAILED, f"签到失败（HTTP {status}）", status
        if looks_like_challenge(response.text):
            raise ChallengeError("D-06：签到请求被挑战拦截，禁止自动重发")
        try:
            body = response.json()
        except ValueError:
            return CheckinStatus.UNVERIFIED, "签到接口返回非 JSON 响应，结果需要核验", status
        if not isinstance(body, dict):
            return CheckinStatus.UNVERIFIED, "签到接口返回的 JSON 结构异常，结果需要核验", status
        message = client.safe_text(body.get("message") or body.get("msg") or "")
        if is_already_checked(message):
            return CheckinStatus.ALREADY, message, status
        accepted = body.get("success") is True or (type(body.get("ret")) is int and body["ret"] == 1) or (type(body.get("code")) is int and body["code"] == 0)
        # [DECISION] 显式 success:false 优先于其他兼容字段，避免互相矛盾的响应误报。
        if body.get("success") is False:
            accepted = False
        if accepted:
            return CheckinStatus.SUCCESS, message or "签到操作已受理", status
        return CheckinStatus.FAILED, message or "签到接口未确认受理", status

    async def checkin(self, client: AsyncSiteClient, creds: CredentialBundle, session: SessionState | None = None) -> CheckinOutcome:
        """D-02/D-05/D-06：准备认证→单次签到→余额和今日流水独立核验。"""
        client.register_secrets([creds.password, creds.username, creds.access_token, creds.github_session, creds.cookies])
        evidence = VerificationEvidence()
        before: BalanceSnapshot | None = None
        after: BalanceSnapshot | None = None
        verified_session: SessionState | None = None
        extra: dict[str, Any] = {}
        api_user = (session.api_user if session else None) or creds.api_user
        result_status, message = CheckinStatus.FAILED, "签到尚未执行"
        if session:
            client.set_cookies(session.cookies, session.cookie_attributes)
        if creds.cookies:
            client.set_cookies(creds.cookies, creds.cookie_attributes)
        if creds.auth_type == "access_token":
            client.set_bearer_token(creds.access_token)
        try:
            if creds.auth_type == "oauth_github":
                raise PermissionError("请先在站点完成授权，再导入本站 Session")
            if creds.auth_type == "access_token" and not creds.access_token:
                raise PermissionError("缺少访问令牌，请更新凭据")
            await client.ensure_waf()
            if creds.auth_type == "password" and not client.dump_cookies().get("session"):
                logged_in = await self.login(client, creds)
                if api_user and logged_in.api_user and api_user != logged_in.api_user:
                    raise PermissionError("登录用户与绑定账号不匹配")
                api_user = logged_in.api_user or api_user
            try:
                before, uid = await self.fetch_balance(client, api_user=api_user)
            except PermissionError:
                if creds.auth_type != "password":
                    raise
                logged_in = await self.login(client, creds)
                api_user = logged_in.api_user or api_user
                before, uid = await self.fetch_balance(client, api_user=api_user)
            api_user = api_user or uid
            verified_session = self.session_state(client, api_user, verified=True)
            try:
                result_status, message, http_status = await self.sign_in(client, api_user=api_user)
                extra["http_status"] = http_status
                evidence.action_accepted = result_status in {CheckinStatus.SUCCESS, CheckinStatus.ALREADY}
                if result_status == CheckinStatus.UNVERIFIED:
                    extra["write_uncertain"] = True
                    evidence.write_uncertain = True
            except WriteUncertain as exc:
                # D-06：先查询流水，绝不补发 POST。
                result_status, message = CheckinStatus.UNVERIFIED, "签到请求超时，已提交结果待核验"
                extra["write_timeout"] = isinstance(exc, TimeoutUnconfirmed)
                extra["write_uncertain"] = True
                evidence.write_uncertain = True
            try:
                after, uid = await self.fetch_balance(client, api_user=api_user)
                verified_session = self.session_state(client, uid or api_user, verified=True)
            except (PermissionError, TransportError, ChallengeError, UntrustedOriginError):
                extra["balance_after_error"] = "签到后余额读取未确认"
            log_ok, confirmed_reward = await self.checkin_log_evidence(client, api_user=api_user)
            evidence.log_confirmed_today = log_ok
            evidence.reward_confirmed = confirmed_reward
            evidence.business_date = self.last_log_date
            evidence.date_source = "ledger_created_at" if self.last_log_date else None
            if result_status == CheckinStatus.SUCCESS and log_ok is not True:
                result_status, message = CheckinStatus.UNVERIFIED, "签到操作已受理，尚未确认当日流水"
            elif result_status == CheckinStatus.UNVERIFIED and log_ok is True:
                result_status, message = CheckinStatus.ALREADY, "请求结果不确定后查询确认存在今日签到流水"
            # D-02/D-05：明确失败绝不因余额上涨或旧流水被升级为成功。
        except PermissionError as exc:
            result_status, message = CheckinStatus.MANUAL_REQUIRED, client.safe_text(str(exc))
        except ChallengeError as exc:
            result_status, message = CheckinStatus.MANUAL_REQUIRED, client.safe_text(str(exc))
        except WriteUncertain:
            extra["write_uncertain"] = True
            evidence.write_uncertain = True
            result_status, message = CheckinStatus.UNVERIFIED, "登录请求超时，结果未确认，请先核验"
            evidence.log_confirmed_today, evidence.reward_confirmed = await self.checkin_log_evidence(client, api_user=api_user)
            evidence.business_date = self.last_log_date
            evidence.date_source = "ledger_created_at" if self.last_log_date else None
            if evidence.log_confirmed_today is True:
                result_status, message = CheckinStatus.ALREADY, "已确认今日签到流水"
        except (TransportError, UntrustedOriginError) as exc:
            result_status, message = CheckinStatus.FAILED, client.safe_text(str(exc))
        delta, usage = 0.0, 0.0
        if before is not None and after is not None:
            delta, usage, net = after.delta(before)
            evidence.balance_delta = delta
            extra["balance_net_delta"] = net
        return CheckinOutcome(result_status, client.safe_text(message), domain_used=client.base_url, balance_before=before, balance_after=after, balance_delta=delta, usage=usage, updated_session=verified_session, verification=evidence, traces=list(client.traces), extra=extra)


AnyRouterProvider = NewAPIProvider
