"""Environment configuration; secrets are excluded from repr and HTML."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WebSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", populate_by_name=True, hide_input_in_errors=True)

    admin_token: SecretStr | None = Field(default=None, validation_alias="ADMIN_TOKEN")
    # Optional console login. When both are set, the Web UI also accepts a
    # username/Argon2id password and issues a signed session cookie; the
    # reverse-proxy X-Admin-Token channel stays valid either way.
    admin_username: str | None = Field(default=None, validation_alias="ADMIN_USERNAME")
    admin_password_hash: SecretStr | None = Field(default=None, validation_alias="ADMIN_PASSWORD_HASH")
    session_ttl_seconds: int = Field(default=43200, ge=300, le=604800, validation_alias="SESSION_TTL_SECONDS")
    db_url: str = Field(default="sqlite:///data/checkin.db", validation_alias=AliasChoices("DB_URL", "CHECKIN_DATABASE_URL"), repr=False)
    secret_key_path: Path = Field(default=Path("data/.secret.key"), validation_alias="SECRET_KEY_PATH")
    instance_lock_path: Path = Field(default=Path("data/.web.lock"), validation_alias="INSTANCE_LOCK_PATH")
    public_base_url: str | None = Field(default=None, validation_alias="PUBLIC_BASE_URL")
    background_tasks_enabled: bool = Field(default=True, validation_alias="ENABLE_BACKGROUND_TASKS")
    site_health_enabled: bool = Field(default=False, validation_alias="SITE_HEALTH_ENABLED")
    site_health_interval_minutes: int = Field(default=30, ge=5, le=1440, validation_alias="SITE_HEALTH_INTERVAL_MINUTES")
    auto_backup_enabled: bool = Field(default=False, validation_alias="AUTO_BACKUP_ENABLED")
    auto_backup_time: str = Field(default="03:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$",
                                  validation_alias="AUTO_BACKUP_TIME")
    auto_backup_keep: int = Field(default=7, ge=1, le=365, validation_alias="AUTO_BACKUP_KEEP")
    sites_json: SecretStr | None = Field(default=None, validation_alias="SITES_JSON")
    feishu_app_id: str | None = Field(default=None, validation_alias="FEISHU_APP_ID")
    feishu_app_secret: SecretStr | None = Field(default=None, validation_alias="FEISHU_APP_SECRET")
    feishu_chat_id: str | None = Field(default=None, validation_alias="FEISHU_CHAT_ID")
    feishu_open_id: str | None = Field(default=None, validation_alias="FEISHU_OPEN_ID")
    feishu_webhook_url: SecretStr | None = Field(default=None, validation_alias="FEISHU_WEBHOOK_URL")
    feishu_webhook_secret: SecretStr | None = Field(default=None, validation_alias="FEISHU_WEBHOOK_SECRET")
    telegram_bot_token: SecretStr | None = Field(default=None, validation_alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str | None = Field(default=None, validation_alias="TELEGRAM_CHAT_ID")
    telegram_proxy_url: SecretStr | None = Field(default=None, validation_alias="TELEGRAM_PROXY_URL")
    notify_strategy: str = Field(default="always", validation_alias="NOTIFY_STRATEGY")

    @field_validator("telegram_proxy_url")
    @classmethod
    def validate_telegram_proxy(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        from checkin_app.core.services import validate_proxy_url

        try:
            validate_proxy_url(value.get_secret_value())
        except ValueError:
            raise ValueError("TELEGRAM_PROXY_URL must be a valid HTTP(S)/SOCKS proxy URL") from None
        return value

    @field_validator("public_base_url")
    @classmethod
    def validate_public_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        try:
            port = parsed.port
        except ValueError:
            raise ValueError("PUBLIC_BASE_URL must be an HTTP(S) origin") from None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"} or (port is not None and not 1 <= port <= 65535):
            raise ValueError("PUBLIC_BASE_URL must be an HTTP(S) origin")
        return value.rstrip("/")

    @field_validator("db_url")
    @classmethod
    def validate_database(cls, value: str) -> str:
        # [DECISION] this release uses the already-accepted SQLite/WAL layer.
        if not value.startswith("sqlite:///"):
            raise ValueError("DB_URL must be a SQLite URL beginning with sqlite:///")
        return value

    @model_validator(mode="after")
    def validate_backup_database(self):
        if self.background_tasks_enabled and self.auto_backup_enabled:
            path = self.db_url.removeprefix("sqlite:///")
            if (not path or path == ":memory:" or path.startswith(("file:", "//"))
                    or "?" in path or "\x00" in path or not Path(path).name):
                raise ValueError("Automatic backups require a plain local SQLite file URL")
        return self

    @field_validator("notify_strategy")
    @classmethod
    def validate_strategy(cls, value: str) -> str:
        if value not in {"always", "fail_only", "on_change"}:
            raise ValueError("Invalid NOTIFY_STRATEGY")
        return value

    @model_validator(mode="after")
    def validate_bot_pairs(self):
        if bool(self.feishu_app_id) != bool(self.feishu_app_secret and self.feishu_app_secret.get_secret_value()):
            raise ValueError("FEISHU_APP_ID and FEISHU_APP_SECRET must be configured together")
        return self

    def configured_token(self) -> str:
        return self.admin_token.get_secret_value() if self.admin_token else ""

    def configured_password_hash(self) -> str:
        return self.admin_password_hash.get_secret_value() if self.admin_password_hash else ""

    def login_enabled(self) -> bool:
        """Console login is opt-in: both a username and a hash must be present."""
        return bool((self.admin_username or "").strip() and self.configured_password_hash().strip())
