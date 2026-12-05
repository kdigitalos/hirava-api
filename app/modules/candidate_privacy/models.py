from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class RetentionSettings(Record):
    """How long personal data of unsuccessful candidates is kept, and whether it is removed automatically."""
    __tablename__ = "candidate_retention_settings"
    __table_args__ = (UniqueConstraint("customer_id"),)
    retention_days: Mapped[int] = mapped_column(Integer, default=180)
    statuses: Mapped[list] = mapped_column(JSON, default=lambda: ["Rejected", "Withdrawn"])
    automatic: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CandidateErasure(Record):
    """Register of candidates whose personal data was removed. Holds no personal data itself."""
    __tablename__ = "candidate_erasures"
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    job_alias: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(Text)
    erased_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    erased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resume_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
