from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class CandidateOffer(Record):
    """Offer for a candidate in the live RMS pipeline (rms_candidate), through to hire."""
    __tablename__ = "candidate_offers"
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    job_alias: Mapped[int] = mapped_column(Integer, index=True)
    designation: Mapped[str] = mapped_column(String(200))
    department: Mapped[str | None] = mapped_column(String(200))
    annual_ctc: Mapped[str] = mapped_column(String(30))
    currency: Mapped[str] = mapped_column(String(3))
    joining_date: Mapped[date] = mapped_column(Date)
    terms: Mapped[str | None] = mapped_column(Text)
    # draft -> approved -> sent -> accepted / declined; withdrawn from draft, approved or sent; hired after accepted.
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    approved_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    link_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    link_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    response: Mapped[dict | None] = mapped_column(JSON)
    employee_id: Mapped[str | None] = mapped_column(String(100))
    hired_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    hired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApplicationStatusLink(Record):
    """Private link a public applicant uses to check their application stage; only its hash is stored."""
    __tablename__ = "application_status_links"
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    link_hash: Mapped[str] = mapped_column(String(64), unique=True)
