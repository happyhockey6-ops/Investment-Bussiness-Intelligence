"""Add the tracked-company universe.

Revision ID: a19e4f683b21
Revises: b4f765e69102
"""

import sqlalchemy as sa
from alembic import op

revision = "a19e4f683b21"
down_revision = "b4f765e69102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tracked_companies",
        sa.Column("cik", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("entity_id", sa.String(13), nullable=False),
        sa.Column("ticker", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "source_document_id", sa.Integer(), sa.ForeignKey("source_documents.id"), nullable=False
        ),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deactivated_at", sa.DateTime(timezone=True)),
        sa.Column("note", sa.String(200)),
        sa.CheckConstraint("cik BETWEEN 1 AND 9999999999", name="ck_tracked_companies_cik"),
        sa.CheckConstraint("length(entity_id) = 13", name="ck_tracked_companies_entity_id"),
        sa.CheckConstraint("length(trim(ticker)) > 0", name="ck_tracked_companies_ticker"),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_tracked_companies_name"),
        sa.CheckConstraint("length(note) <= 200", name="ck_tracked_companies_note"),
        sa.CheckConstraint(
            "(active AND deactivated_at IS NULL) OR (NOT active AND deactivated_at IS NOT NULL)",
            name="ck_tracked_companies_state",
        ),
    )


def downgrade() -> None:
    op.drop_table("tracked_companies")
