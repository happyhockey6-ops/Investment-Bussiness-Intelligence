"""Current tracked-company membership and its SEC listing evidence."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ibi.db.base import Base


class TrackedCompanyRecord(Base):
    __tablename__ = "tracked_companies"
    __table_args__ = (
        CheckConstraint("cik BETWEEN 1 AND 9999999999", name="ck_tracked_companies_cik"),
        CheckConstraint("length(entity_id) = 13", name="ck_tracked_companies_entity_id"),
        CheckConstraint("length(trim(ticker)) > 0", name="ck_tracked_companies_ticker"),
        CheckConstraint("length(trim(name)) > 0", name="ck_tracked_companies_name"),
        CheckConstraint("length(note) <= 200", name="ck_tracked_companies_note"),
        CheckConstraint(
            "(active AND deactivated_at IS NULL) OR (NOT active AND deactivated_at IS NOT NULL)",
            name="ck_tracked_companies_state",
        ),
    )

    cik: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    entity_id: Mapped[str] = mapped_column(String(13))
    ticker: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    source_document_id: Mapped[int] = mapped_column(ForeignKey("source_documents.id"))
    active: Mapped[bool]
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(200))
