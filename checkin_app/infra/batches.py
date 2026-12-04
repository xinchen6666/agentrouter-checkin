"""Durable manual jobs contain public IDs/results, never credential bundles."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel

from checkin_app.infra.models import utcnow


class BatchRunModel(SQLModel, table=True):
    __tablename__ = "batch_runs"

    id: str = Field(primary_key=True)
    request_key: str = Field(unique=True, index=True)
    scope: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    trigger: str = "manual"
    status: str = Field(default="queued", index=True)
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None


class BatchItemModel(SQLModel, table=True):
    __tablename__ = "batch_items"
    __table_args__ = (UniqueConstraint("batch_id", "account_id"),)

    id: int | None = Field(default=None, primary_key=True)
    batch_id: str = Field(foreign_key="batch_runs.id", index=True)
    # Completed snapshots survive account deletion without a foreign key. Active
    # batch targets are fenced against deletion/rebinding by AccountService in
    # the same write transaction, before a SQLite integer ID could be reused.
    account_id: int
    site_key: str
    status: str = "queued"
    result: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    started_at: datetime | None = None
    finished_at: datetime | None = None
