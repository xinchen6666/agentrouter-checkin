"""领域类型：全部模块共用的数据契约（见 docs/FINAL_PLAN.md 第 3 节）。"""

from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Any, Literal


class CheckinStatus(str, enum.Enum):
    SUCCESS = "success"  # 接口成功且当日流水/到账已确认
    ALREADY = "already"  # 今日已签到（幂等正常）
    UNVERIFIED = "unverified"  # 操作已提交或已完成，但到账/流水未确认（当日不死循环重跑）
    FAILED = "failed"  # 网络/临时错误（允许按策略先核验再有限重试）
    MANUAL_REQUIRED = "manual_required"  # 凭据失效/密码错误/强制滑块（熔断暂停并强告警）

    @property
    def is_ok(self) -> bool:
        return self in (CheckinStatus.SUCCESS, CheckinStatus.ALREADY)


@dataclass(frozen=True)
class SiteSpec:
    key: str
    name: str
    kind: Literal["anyrouter", "agentrouter", "newapi"]
    base_url: str
    backup_urls: tuple[str, ...] = ()
    timezone: str = "Asia/Shanghai"
    login_path: str = "/login"
    login_api_path: str = "/api/user/login"
    logout_api_path: str | None = "/api/user/logout"
    logout_method: Literal["GET", "POST"] = "GET"
    sign_in_path: str | None = "/api/user/sign_in"
    user_info_path: str = "/api/user/self"
    checkin_log_path: str | None = "/api/log/self"
    api_user_header: str = "new-api-user"
    quota_per_unit: float = 500_000.0
    waf_cookie_names: tuple[str, ...] = ()
    proxy_url: str | None = None

    @property
    def trusted_origins(self) -> tuple[str, ...]:
        """仅允许向此白名单内的 Origin 发送凭据与接收 Cookie。"""
        return (self.base_url.rstrip("/"), *(u.rstrip("/") for u in self.backup_urls))

    @property
    def needs_waf(self) -> bool:
        return bool(self.waf_cookie_names)

    @property
    def implicit_checkin(self) -> bool:
        return self.sign_in_path is None


#: 内置站点种子（严格对应真实需求：AnyRouter + AgentRouter）
BUILTIN_SITES: dict[str, SiteSpec] = {
    "anyrouter": SiteSpec(
        key="anyrouter",
        name="AnyRouter",
        kind="anyrouter",
        base_url="https://anyrouter.top",
        sign_in_path="/api/user/sign_in",
        checkin_log_path="/api/log/self",
        waf_cookie_names=("acw_tc", "cdn_sec_tc", "acw_sc__v2"),
    ),
    "agentrouter": SiteSpec(
        key="agentrouter",
        name="AgentRouter",
        kind="agentrouter",
        # 官方 FAQ (id=1): "新域名：ps.air-outer.com（旧域名：agentrouter.org）"
        base_url="https://ps.air-outer.com",
        backup_urls=("https://agentrouter.org",),
        sign_in_path=None,  # 官方 FAQ (id=3): "需要退出后重新登陆才会到账"
        checkin_log_path="/api/log/self",
        waf_cookie_names=("acw_tc",),
    ),
}

ALREADY_KEYWORDS = (
    "已经签到",
    "已签到",
    "重复签到",
    "已经签过",
    "already checked",
    "already signed",
    "already sign in",
)


def is_already_checked(message: str) -> bool:
    low = (message or "").lower()
    return any(k.lower() in low for k in ALREADY_KEYWORDS)


@dataclass
class CredentialBundle:
    auth_type: Literal["password", "session", "access_token", "oauth_github"]
    username: str | None = None
    password: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    access_token: str | None = None
    github_session: str | None = None
    api_user: str | None = None
    proxy_override: str | None = None
    # D-03：导入/续期 Cookie 的域与路径不能在 dict 扁平化时丢失。
    cookie_attributes: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class BalanceSnapshot:
    quota: float = 0.0
    used: float = 0.0
    raw_quota: int = 0
    raw_used: int = 0

    @property
    def total(self) -> float:
        return self.quota + self.used

    def delta(self, before: BalanceSnapshot) -> tuple[float, float, float]:
        """返回 (总池变化量, 期间消耗量, 可用余额净变化)。注意：总池变化不等同于确认签到奖励。"""
        pool_diff = round(self.total - before.total, 6)
        usage = round(self.used - before.used, 6)
        net = round(self.quota - before.quota, 6)
        return pool_diff, usage, net


@dataclass
class HttpTrace:
    method: str
    url: str
    status_code: int | None
    elapsed_ms: int
    waf_solved: bool = False
    note: str = ""
    snippet: str = ""  # 仅存脱敏后的前 240 字符

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "url": self.url,
            "status": self.status_code,
            "ms": self.elapsed_ms,
            "waf": self.waf_solved,
            "note": self.note,
            "snippet": self.snippet,
        }


@dataclass
class SessionState:
    cookies: dict[str, str] = field(default_factory=dict)
    api_user: str | None = None
    verified: bool = False
    session_created_at: int | None = None  # 若能从 cookie 解出则记录，否则为 None（有效期未知）
    # D-03：保留 domain/path/secure/host_only 属性，供凭据安全滚动写回。
    cookie_attributes: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class VerificationEvidence:
    """将“操作受理”、“当日签到流水确认”、“余额变动”三者严格拆开记录。"""

    action_accepted: bool = False  # sign_in 或 login 接口本身是否返回成功
    log_confirmed_today: bool | None = None  # None=未查到/接口不可用, True=确认有今日type=4记录, False=明确无今日记录
    balance_delta: float | None = None  # 总池变化（可能含充值/邀请，仅供参考）
    reward_confirmed: float | None = None  # 仅在流水明确给出 quota 或无其他变动干扰时填写
    # D-05/D-10：保留登录接口明确返回的幂等标志，不与流水确认混为一谈。
    login_checked_in: bool | None = None
    business_date: str | None = None  # verified site-local ledger date
    date_source: str | None = None
    write_uncertain: bool = False


@dataclass
class CheckinOutcome:
    status: CheckinStatus
    message: str
    domain_used: str = ""
    balance_before: BalanceSnapshot | None = None
    balance_after: BalanceSnapshot | None = None
    balance_delta: float = 0.0
    usage: float = 0.0
    updated_session: SessionState | None = None
    verification: VerificationEvidence = field(default_factory=VerificationEvidence)
    traces: list[HttpTrace] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_ok(self) -> bool:
        return self.status.is_ok

    def summary(self) -> str:
        if self.balance_after is None:
            return f"[{self.status.value}] {self.message}"
        sign = "+" if self.balance_delta >= 0 else ""
        return (
            f"[{self.status.value}] {self.message} | 余额 ${self.balance_after.quota:.2f}"
            f"（变动 {sign}${self.balance_delta:.2f}，已用 ${self.usage:.2f}）"
        )
