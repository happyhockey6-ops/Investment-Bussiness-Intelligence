"""Track delivery of audited refresh history per Telegram recipient."""

import sqlalchemy as sa
from alembic import op

revision = "ab6d47c903e1"
down_revision = "e36a91d52b74"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "telegram_refresh_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("recipient_slot", sa.Integer(), nullable=False),
        sa.Column("chat_fingerprint", sa.CHAR(64), nullable=False),
        sa.Column("refresh_run_id", sa.Integer(), sa.ForeignKey("refresh_runs.id"), nullable=False),
        sa.Column(
            "telegram_run_id", sa.Integer(), sa.ForeignKey("telegram_runs.id"), nullable=False
        ),
        sa.Column("report_local_date", sa.Date(), nullable=False),
        sa.Column("reported_completeness", sa.String(16), nullable=False),
        sa.Column("reported_status", sa.String(16), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("recipient_slot IN (1,2)", name="ck_refresh_report_slot"),
        sa.CheckConstraint(
            "reported_completeness IN ('complete','incomplete')",
            name="ck_refresh_report_completeness",
        ),
        sa.UniqueConstraint(
            "chat_fingerprint", "refresh_run_id", name="uq_refresh_report_recipient"
        ),
    )
    op.create_index(
        "ix_telegram_refresh_reports_refresh_run_id", "telegram_refresh_reports", ["refresh_run_id"]
    )


def downgrade():
    op.drop_table("telegram_refresh_reports")
