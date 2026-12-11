from datetime import date, datetime

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ibi.db.base import Base


class Recipient:
    id: Mapped[int] = mapped_column(primary_key=True)
    recipient_slot: Mapped[int]
    chat_fingerprint: Mapped[str] = mapped_column(String(64))
    report_local_date: Mapped[date]


class TelegramDelivery(Recipient, Base):
    __tablename__ = "telegram_deliveries"
    __table_args__ = (
        CheckConstraint("recipient_slot IN (1,2)", name="ck_delivery_slot"),
        UniqueConstraint("chat_fingerprint", "accession_number", name="uq_delivery_accession"),
    )
    accession_number: Mapped[str] = mapped_column(String(32))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramRun(Recipient, Base):
    __tablename__ = "telegram_runs"
    __table_args__ = (
        CheckConstraint("recipient_slot IN (1,2)", name="ck_telegram_run_slot"),
        CheckConstraint(
            "status IN ('sent','failed','skipped_duplicate')", name="ck_telegram_status"
        ),
        Index(
            "uq_telegram_sent_day",
            "chat_fingerprint",
            "report_local_date",
            unique=True,
            postgresql_where=text("status = 'sent'"),
            sqlite_where=text("status = 'sent'"),
        ),
    )
    status: Mapped[str] = mapped_column(String(20))
    messages_sent: Mapped[int]
    error_category: Mapped[str | None] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramRefreshReport(Recipient, Base):
    __tablename__ = "telegram_refresh_reports"
    __table_args__ = (
        CheckConstraint("recipient_slot IN (1,2)", name="ck_refresh_report_slot"),
        CheckConstraint(
            "reported_completeness IN ('complete','incomplete')",
            name="ck_refresh_report_completeness",
        ),
        UniqueConstraint("chat_fingerprint", "refresh_run_id", name="uq_refresh_report_recipient"),
    )
    chat_fingerprint: Mapped[str] = mapped_column(CHAR(64))
    refresh_run_id: Mapped[int] = mapped_column(ForeignKey("refresh_runs.id"), index=True)
    telegram_run_id: Mapped[int] = mapped_column(ForeignKey("telegram_runs.id"))
    reported_completeness: Mapped[str] = mapped_column(String(16))
    reported_status: Mapped[str] = mapped_column(String(16))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
