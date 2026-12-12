"""SQLite 持久化模型：D-04 种子、D-05 核验证据、D-08 通知事务。"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, Column, LargeBinary, String, UniqueConstraint
from sqlmodel import Field, SQLModel

from checkin_app.providers.types import SiteSpec


def utcnow() -> datetime:
    """持久化统一使用 UTC；D-01 的站点日期由协议层单独换算。"""
    return datetime.now(UTC)


class SiteModel(SQLModel, table=True):
    """完整保存 SiteSpec，D-03/D-09/D-10 配置往返不丢失。"""

    __tablename__ = "sites"

    id: int | None = Field(default=None, primary_key=True)
    key: str = Field(unique=True, index=True)
    name: str
    kind: str
    base_url: str
    backup_urls: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    timezone: str = "Asia/Shanghai"
    login_path: str = "/login"
    login_api_path: str = "/api/user/login"
    logout_api_path: str | None = "/api/user/logout"
    logout_method: str = "GET"
    sign_in_path: str | None = Field(default="/api/user/sign_in", sa_column=Column(String().evaluates_none(), nullable=True))
    user_info_path: str = "/api/user/self"
    checkin_log_path: str | None = "/api/log/self"
    api_user_header: str = "new-api-user"
    quota_per_unit: float = 500_000.0
    waf_cookie_names: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    proxy_url: str | None = None
    proxy_cipher: bytes | None = Field(default=None, sa_column=Column(LargeBinary))
    enabled: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @classmethod
    def from_spec(cls, site: SiteSpec) -> SiteModel:
        """从数据契约创建种子，D-04/D-09 不改变域名顺序。"""
        values = asdict(site)
        values["backup_urls"] = list(site.backup_urls)
        values["waf_cookie_names"] = list(site.waf_cookie_names)
        return cls(**values)

    def to_spec(self, secret_box=None) -> SiteSpec:
        """还原协议配置，D-03 白名单从主备域名派生。"""
        values = {key: getattr(self, key) for key in SiteSpec.__dataclass_fields__}
        values["backup_urls"] = tuple(self.backup_urls)
        values["waf_cookie_names"] = tuple(self.waf_cookie_names)
        if self.proxy_cipher is not None and secret_box is not None:
            values["proxy_url"] = secret_box.decrypt(self.proxy_cipher)["proxy_url"]
        elif self.proxy_cipher is not None:
            values["proxy_url"] = None  # display projections must not become connection URLs
        return SiteSpec(**values)


class AccountModel(SQLModel, table=True):
    """账号凭据只存 Fernet 密文；D-07/D-12 保留调度和熔断状态。"""

    __tablename__ = "accounts"

    id: int | None = Field(default=None, primary_key=True)
    site_id: int | None = Field(default=None, foreign_key="sites.id", index=True)
    site_key: str = Field(default="", index=True)
    name: str
    auth_type: str = "session"
    secret_cipher: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    enabled: bool = True
    cron_expr: str = "0 1 * * *"
    jitter_seconds: int = 1800
    # Reserved legacy field; scheduling/display intentionally use the site's IANA timezone.
    timezone: str | None = None
    next_run_at: datetime | None = Field(default=None, index=True)
    last_run_at: datetime | None = None
    last_success_date: str | None = None
    last_status: str | None = None
    manual_hold: bool = False
    consecutive_failures: int = 0
    proxy_override: str | None = None
    session_created_at: int | None = None
    # UTC expiry of an explicit session Cookie, not an estimate from issuance.
    session_expires_at: datetime | None = None
    api_user: str | None = None
    credential_version: int = 1
    # Nullable for legacy SQLite clients that insert rows without the new field.
    selection_revision: str | None = Field(default_factory=lambda: uuid4().hex)
    group_name: str = Field(default="", sa_column=Column(String, nullable=False, server_default=""))
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    execution_phase: str | None = None
    execution_trigger: str | None = None
    execution_started_at: datetime | None = None
    execution_version: int | None = None
    claim_token: str | None = None
    claimed_at: datetime | None = None
    running_until: datetime | None = None
    note: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class RunLogModel(SQLModel, table=True):
    """一次执行及三层证据；D-05/D-06/D-08 不把余额上涨冒充签到。"""

    __tablename__ = "run_logs"

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key="accounts.id", index=True)
    site_key: str = Field(default="", index=True)
    status: str = Field(index=True)
    message: str = ""
    trigger: str = "manual"
    domain_used: str = ""
    balance_before: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    balance_after: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    reward: float = 0.0
    balance_delta: float = 0.0
    usage: float = 0.0
    traces: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    evidence: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    business_date: str | None = Field(default=None, index=True)
    provider_started_at: datetime | None = None
    started_at: datetime = Field(default_factory=utcnow, index=True)
    finished_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class NotifyChannelModel(SQLModel, table=True):
    """通知目标配置；D-07/D-08 密文配置与发件队列分离。"""

    __tablename__ = "notify_channels"

    id: int | None = Field(default=None, primary_key=True)
    name: str = ""
    kind: str
    enabled: bool = True
    strategy: str = "always"
    secret_cipher: bytes | None = Field(default=None, sa_column=Column(LargeBinary))
    config: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class BotBindingModel(SQLModel, table=True):
    """Bot 身份绑定；D-07 消息链路只保存标识和权限。"""

    __tablename__ = "bot_bindings"

    id: int | None = Field(default=None, primary_key=True)
    platform: str = Field(index=True)
    user_id: str = Field(index=True)
    chat_id: str | None = None
    display_name: str = ""
    enabled: bool = True
    is_admin: bool = False
    binding_code: str | None = None
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class AppSettingModel(SQLModel, table=True):
    """应用设置；D-07 敏感内容由 SecretBox 加密后写 secret_cipher。"""

    __tablename__ = "app_settings"

    key: str = Field(primary_key=True)
    value: Any = Field(default=None, sa_column=Column(JSON))
    secret_cipher: bytes | None = Field(default=None, sa_column=Column(LargeBinary))
    updated_at: datetime = Field(default_factory=utcnow)


class _Delivery(SQLModel):
    """Shared retry state; a daily report must not require a synthetic RunLog."""

    id: int | None = Field(default=None, primary_key=True)
    channel_id: int | None = Field(default=None, foreign_key="notify_channels.id")
    payload: dict[str, Any] = Field(default_factory=dict, sa_type=JSON)
    status: str = Field(default="pending", index=True)
    retry_count: int = 0
    last_error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    sent_at: datetime | None = None
    last_attempt_at: datetime | None = None
    next_retry_at: datetime | None = None


class NotificationOutboxModel(_Delivery, table=True):
    """D-08：与 RunLog 同一事务入队，通知重试只更新此表。"""

    __tablename__ = "notification_outbox"
    run_id: int = Field(foreign_key="run_logs.id", index=True)
    channel_kind: str = ""


class DailyDigestModel(_Delivery, table=True):
    """One immutable aggregate per Shanghai day and opted-in destination."""

    __tablename__ = "daily_digests"
    __table_args__ = (UniqueConstraint("report_day", "channel_id"),)
    report_day: str


NotifyOutboxModel = NotificationOutboxModel


class BotMessageModel(SQLModel, table=True):
    """Durable at-most-once command reservation, including abandoned executions."""
    __tablename__ = "bot_messages"
    __table_args__ = (UniqueConstraint("platform", "chat_id", "message_id"),)
    id: int | None = Field(default=None, primary_key=True)
    platform: str
    chat_id: str
    message_id: str
    status: str = "processing"
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
