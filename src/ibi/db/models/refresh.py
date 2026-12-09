"""Operational SEC refresh audit records."""

from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ibi.db.base import Base


def choices(column: str, *values: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IN {values!r}")


class RefreshRunRecord(Base):
    __tablename__ = "refresh_runs"
    __table_args__ = (
        choices("status", "running", "succeeded", "partial", "failed", "abandoned"),
        choices("trigger", "manual", "scheduled"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    trigger: Mapped[str] = mapped_column(String(16))
    companies_planned: Mapped[int]
    companies_interrupted: Mapped[int] = mapped_column(server_default=text("0"))
    companies_total: Mapped[int] = mapped_column(server_default=text("0"))
    companies_changed: Mapped[int] = mapped_column(server_default=text("0"))
    companies_unchanged: Mapped[int] = mapped_column(server_default=text("0"))
    companies_failed: Mapped[int] = mapped_column(server_default=text("0"))
    http_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    abort_reason: Mapped[str | None] = mapped_column(String(64))


_DISPOSITIONS = (
    "archived",
    "unchanged",
    "baseline_unusable",
    "unavailable",
    "not_fetched",
    "fetched",
    "fetch_failed",
)


class RefreshItemRecord(Base):
    __tablename__ = "refresh_items"
    __table_args__ = (
        choices("status", "changed", "unchanged", "failed", "running", "interrupted"),
        CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)", name="ck_refresh_item_completion"
        ),
        choices("submissions_disposition", *_DISPOSITIONS),
        choices("companyfacts_disposition", *_DISPOSITIONS),
        choices(
            "metrics_status",
            "built",
            "skipped_unchanged",
            "failed",
            "not_requested",
            "pending",
            "interrupted",
        ),
        UniqueConstraint("run_id", "cik"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("refresh_runs.id"))
    cik: Mapped[int] = mapped_column(BigInteger)
    entity_id: Mapped[str] = mapped_column(String(13))
    ticker: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    failure_stage: Mapped[str | None] = mapped_column(String(32))
    error_category: Mapped[str | None] = mapped_column(String(64))
    error_type: Mapped[str | None] = mapped_column(String(100))
    error_summary: Mapped[str | None] = mapped_column(String(300))
    submissions_disposition: Mapped[str] = mapped_column(String(20))
    submissions_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    submissions_source_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_documents.id")
    )
    companyfacts_disposition: Mapped[str] = mapped_column(String(20))
    companyfacts_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    companyfacts_source_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_documents.id")
    )
    filings_written: Mapped[int]
    facts_written: Mapped[int]
    metrics_status: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int | None]


class RefreshMetricCheckRecord(Base):
    __tablename__ = "refresh_metric_checks"
    __table_args__ = (
        choices("outcome", "created", "unchanged", "skipped_verified"),
        UniqueConstraint("item_id", "metric_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("refresh_items.id"))
    metric_id: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(20))
    generation_id: Mapped[int | None] = mapped_column(ForeignKey("metric_generations.id"))
    fact_watermark: Mapped[int] = mapped_column(BigInteger)
    filing_watermark: Mapped[int] = mapped_column(BigInteger)
    quarantine_watermark: Mapped[int] = mapped_column(BigInteger)
    policy_manifest_hash: Mapped[str] = mapped_column(CHAR(64))
