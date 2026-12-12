"""Latest public status only; no endpoint, proxy, response text or credentials."""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import DDL, event
from sqlmodel import Field, SQLModel


class SiteHealthModel(SQLModel, table=True):
    __tablename__ = "site_health"

    site_id: int = Field(primary_key=True, foreign_key="sites.id", ondelete="CASCADE")
    generation: str = Field(default_factory=lambda: uuid4().hex)
    checked_at: datetime | None = None  # Null until the first probe finishes.
    status: str | None = None
    latency_ms: int | None = None
    http_status: int | None = None
    quota_mismatch: bool = False
    consecutive_failures: int = 0
    last_success_at: datetime | None = None


# Both a completed snapshot and an in-flight generation belong to the exact
# site configuration. Invalidate in the writer's transaction, even on a frozen
# clock or a proxy-only edit, without copying any configuration into this table.
event.listen(SiteHealthModel.__table__, "after_create", DDL("""
    CREATE TRIGGER IF NOT EXISTS invalidate_site_health AFTER UPDATE ON sites
    BEGIN DELETE FROM site_health WHERE site_id = OLD.id; END
""").execute_if(dialect="sqlite"))
