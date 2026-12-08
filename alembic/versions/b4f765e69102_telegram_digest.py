"""Private Telegram delivery receipts and daily outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "b4f765e69102"
down_revision = "d6f8a1b2c390"
branch_labels = None
depends_on = None


def recipient_columns():
    return (
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("recipient_slot", sa.Integer, nullable=False),
        sa.Column("chat_fingerprint", sa.String(64), nullable=False),
        sa.Column("report_local_date", sa.Date, nullable=False),
    )


def upgrade():
    op.create_table(
        "telegram_deliveries",
        *recipient_columns(),
        sa.Column("accession_number", sa.String(32), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("recipient_slot IN (1,2)", name="ck_delivery_slot"),
        sa.UniqueConstraint("chat_fingerprint", "accession_number", name="uq_delivery_accession"),
    )
    op.create_table(
        "telegram_runs",
        *recipient_columns(),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("messages_sent", sa.Integer, nullable=False),
        sa.Column("error_category", sa.String(32)),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("recipient_slot IN (1,2)", name="ck_telegram_run_slot"),
        sa.CheckConstraint(
            "status IN ('sent','failed','skipped_duplicate')", name="ck_telegram_status"
        ),
    )
    op.create_index(
        "uq_telegram_sent_day",
        "telegram_runs",
        ["chat_fingerprint", "report_local_date"],
        unique=True,
        postgresql_where=sa.text("status = 'sent'"),
        sqlite_where=sa.text("status = 'sent'"),
    )


def downgrade():
    op.drop_table("telegram_runs")
    op.drop_table("telegram_deliveries")
