"""SEC refresh audit history

Revision ID: e36a91d52b74
Revises: a19e4f683b21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e36a91d52b74"
down_revision: str | None = "a19e4f683b21"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "refresh_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("companies_planned", sa.Integer(), nullable=False),
        sa.Column(
            "companies_interrupted", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("companies_total", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("companies_changed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("companies_unchanged", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("companies_failed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("http_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("abort_reason", sa.String(length=64), nullable=True),
        sa.CheckConstraint("status IN ('running', 'succeeded', 'partial', 'failed', 'abandoned')"),
        sa.CheckConstraint("trigger IN ('manual', 'scheduled')"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "refresh_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("cik", sa.BigInteger(), nullable=False),
        sa.Column("entity_id", sa.String(length=13), nullable=False),
        sa.Column("ticker", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("failure_stage", sa.String(length=32), nullable=True),
        sa.Column("error_category", sa.String(length=64), nullable=True),
        sa.Column("error_type", sa.String(length=100), nullable=True),
        sa.Column("error_summary", sa.String(length=300), nullable=True),
        sa.Column("submissions_disposition", sa.String(length=20), nullable=False),
        sa.Column("submissions_sha256", sa.CHAR(length=64), nullable=True),
        sa.Column("submissions_source_document_id", sa.Integer(), nullable=True),
        sa.Column("companyfacts_disposition", sa.String(length=20), nullable=False),
        sa.Column("companyfacts_sha256", sa.CHAR(length=64), nullable=True),
        sa.Column("companyfacts_source_document_id", sa.Integer(), nullable=True),
        sa.Column("filings_written", sa.Integer(), nullable=False),
        sa.Column("facts_written", sa.Integer(), nullable=False),
        sa.Column("metrics_status", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "companyfacts_disposition IN ('archived', 'unchanged', "
            "'baseline_unusable', 'unavailable', 'not_fetched', 'fetched', 'fetch_failed')"
        ),
        sa.CheckConstraint(
            "metrics_status IN ('built', 'skipped_unchanged', 'failed', "
            "'not_requested', 'pending', 'interrupted')"
        ),
        sa.CheckConstraint(
            "status IN ('changed', 'unchanged', 'failed', 'running', 'interrupted')"
        ),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)", name="ck_refresh_item_completion"
        ),
        sa.CheckConstraint(
            "submissions_disposition IN ('archived', 'unchanged', "
            "'baseline_unusable', 'unavailable', 'not_fetched', 'fetched', 'fetch_failed')"
        ),
        sa.ForeignKeyConstraint(
            ["companyfacts_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["refresh_runs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["submissions_source_document_id"],
            ["source_documents.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "cik"),
    )
    op.create_table(
        "refresh_metric_checks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("metric_id", sa.Text(), nullable=False),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("generation_id", sa.Integer(), nullable=True),
        sa.Column("fact_watermark", sa.BigInteger(), nullable=False),
        sa.Column("filing_watermark", sa.BigInteger(), nullable=False),
        sa.Column("quarantine_watermark", sa.BigInteger(), nullable=False),
        sa.Column("policy_manifest_hash", sa.CHAR(length=64), nullable=False),
        sa.CheckConstraint("outcome IN ('created', 'unchanged', 'skipped_verified')"),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["metric_generations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["refresh_items.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("item_id", "metric_id"),
    )


def downgrade() -> None:
    op.drop_table("refresh_metric_checks")
    op.drop_table("refresh_items")
    op.drop_table("refresh_runs")
