"""A Web-created invitation can discover an identity but never authorize it."""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Field, SQLModel

from checkin_app.infra.models import utcnow


class BotBindingRequestModel(SQLModel, table=True):
    """Only a hash is persisted; a captured request awaits an explicit Web grant."""

    __tablename__ = "bot_binding_requests"

    id: int | None = Field(default=None, primary_key=True)
    platform: str = Field(index=True)
    code_hash: str | None = Field(default=None, unique=True, index=True)
    status: str = Field(default="issued", index=True)
    user_id: str | None = None
    chat_id: str | None = None
    binding_id: int | None = None  # audit reference, not an FK that prevents revocation
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime = Field(index=True)
    submitted_at: datetime | None = None
    resolved_at: datetime | None = None
