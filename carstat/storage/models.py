"""Postgres schema. One DB everywhere (local docker-compose, Render Postgres in prod)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from carstat.core.models import utcnow


class Base(DeclarativeBase):
    pass


def _now_col() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(String(20), index=True)  # queued|running|done|no_data|needs_human|error
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    schema_name: Mapped[str | None] = mapped_column(String(40))
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    route: Mapped[str | None] = mapped_column(String(20))
    attempts: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)  # records new/updated/invalid
    error: Mapped[str | None] = mapped_column(Text)
    api_key_id: Mapped[int | None] = mapped_column(ForeignKey("api_keys.id", ondelete="SET NULL"))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    queue: Mapped[str | None] = mapped_column(String(20))  # light | browser (current/last pool)
    webhook_url: Mapped[str | None] = mapped_column(Text)
    tries: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey("schedules.id", ondelete="SET NULL", name="fk_jobs_schedule_id"), index=True
    )
    created_at: Mapped[datetime] = _now_col()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobRecord(Base):
    """Which records a job produced or re-observed (a record keeps only its *last* job)."""

    __tablename__ = "job_records"

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id", ondelete="CASCADE"), primary_key=True, index=True)
    change: Mapped[str] = mapped_column(String(10))  # new | updated | unchanged | invalid


class Site(Base):
    """Route memory per domain (was profiles.json in phase 1)."""

    __tablename__ = "sites"

    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    profile: Mapped[dict[str, Any]] = mapped_column(JSONB)  # SiteProfile, validated by pydantic
    winning_route: Mapped[str | None] = mapped_column(String(20))  # denormalized for querying
    needs_stealth: Mapped[bool] = mapped_column(Boolean, default=False)
    failure_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, server_default=func.now()
    )


class RawResponse(Base):
    """Every payload we fetched, kept for re-normalization. Body is zlib-compressed; large bodies can move
    to object storage later (storage_key) without a schema change."""

    __tablename__ = "raw_responses"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    domain: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str | None] = mapped_column(String(255))  # normalizer source (domain or api-anything site)
    url: Mapped[str | None] = mapped_column(Text)
    route: Mapped[str] = mapped_column(String(20))
    content_type: Mapped[str | None] = mapped_column(String(255))
    body_sha256: Mapped[str] = mapped_column(String(64), index=True)
    body_size: Mapped[int] = mapped_column(Integer)
    body: Mapped[bytes | None] = mapped_column(LargeBinary)  # zlib
    storage_key: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # adapter's structured output (pre-normalize)
    fetched_at: Mapped[datetime] = _now_col()


class Record(Base):
    __tablename__ = "records"
    __table_args__ = (
        UniqueConstraint("schema_name", "dedupe_key", name="uq_records_schema_dedupe"),
        Index("ix_records_data_gin", "data", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    schema_name: Mapped[str] = mapped_column(String(40), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(255))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    valid: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    errors: Mapped[list[Any] | None] = mapped_column(JSONB)
    source: Mapped[str | None] = mapped_column(String(255), index=True)  # domain or api-anything site
    source_url: Mapped[str | None] = mapped_column(Text)
    last_job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    raw_response_id: Mapped[int | None] = mapped_column(ForeignKey("raw_responses.id", ondelete="SET NULL"))
    first_seen: Mapped[datetime] = _now_col()
    last_seen: Mapped[datetime] = _now_col()


class RecordHistory(Base):
    """One row per changed field per observation (price drops, status changes...)."""

    __tablename__ = "record_history"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id", ondelete="CASCADE"), index=True)
    field: Mapped[str] = mapped_column(String(100))
    old_value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    new_value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    changed_at: Mapped[datetime] = _now_col()


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 of the key; key shown once
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, default=60)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _now_col()
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Schedule(Base):
    """A saved request that re-runs on a cron expression (UTC). The light worker submits due ones."""

    __tablename__ = "schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    cron: Mapped[str] = mapped_column(String(120))
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    webhook_url: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    api_key_id: Mapped[int | None] = mapped_column(ForeignKey("api_keys.id", ondelete="SET NULL"))
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # no FK: avoids a jobs<->schedules cycle
    runs: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = _now_col()
