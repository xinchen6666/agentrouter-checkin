"""AgentRouter 邮箱登录签到；D-01/D-05/D-06/D-10/D-11 核验链路。"""

from __future__ import annotations

import asyncio
from typing import Any

from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.transport import AsyncSiteClient, ChallengeError, TimeoutUnconfirmed, TransportError, UntrustedOriginError, WriteUncertain, write_json
from checkin_app.providers.types import BalanceSnapshot, CheckinOutcome, CheckinStatus, CredentialBundle, SessionState, VerificationEvidence


class AgentRouterProvider(NewAPIProvider):
    """D-10：有旧会话先退出，再用干净上下文邮箱登录触发每日额度。"""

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
            if extra.get("read_only"):
                before = after
                result_status = CheckinStatus.ALREADY if log_ok is True else CheckinStatus.UNVERIFIED
                message = "已确认今日签到流水（会话只读核验）" if log_ok is True else "会话有效，但未确认今日签到，请使用邮箱密码重登"
            elif extra.get("zero_quota_unresolved") or after is None or extra.get("balance_error"):
                result_status, message = CheckinStatus.UNVERIFIED, "登录已受理，余额展示异常或尚未确认"
            elif evidence.login_checked_in is True and not confirmed_reward:
                result_status, message = CheckinStatus.ALREADY, "登录接口明确返回今日已签到"
            elif log_ok is True:
                result_status, message = CheckinStatus.SUCCESS, "邮箱重登完成，已确认今日签到流水"
            else:
                result_status, message = CheckinStatus.UNVERIFIED, "邮箱重登已受理，尚未确认今日签到流水"
        except WriteUncertain as exc:
            extra["write_timeout"] = isinstance(exc, TimeoutUnconfirmed)
            extra["write_uncertain"] = True
            evidence.write_uncertain = True
            extra["timeout_phase"] = phase
            # D-06：先查流水，绝不自动再登录或补发 POST。
            evidence.log_confirmed_today, evidence.reward_confirmed = await self.checkin_log_evidence(client, api_user=api_user)
            evidence.business_date = self.last_log_date
            evidence.date_source = "ledger_created_at" if self.last_log_date else None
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
        return CheckinOutcome(result_status, client.safe_text(message), domain_used=client.base_url, balance_before=before, balance_after=after, updated_session=verified_session, verification=evidence, traces=list(client.traces), extra=extra)
