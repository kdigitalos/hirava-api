"""Résumé repository: one searchable record per résumé, uploaded to the library or indexed from a job application."""
from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class ResumeDocument(Record):
    __tablename__ = "resume_documents"
    __table_args__ = (UniqueConstraint("customer_id", "receipt", name="uq_resume_documents_receipt"),)
    # "upload" = added to the library directly; "application" = indexed from a job application.
    source: Mapped[str] = mapped_column(String(20))
    # The application row (rms_candidate.id) for source "application"; None for library uploads.
    candidate_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    # File lives at resumes/<receipt>.pdf, the same place career applications keep theirs.
    receipt: Mapped[str] = mapped_column(String(32))
    file_name: Mapped[str] = mapped_column(String(255), default="resume.pdf")
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str | None] = mapped_column(String(320), index=True, nullable=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    experience_years: Mapped[float | None] = mapped_column(Float, nullable=True)
    skills: Mapped[list] = mapped_column(JSON, default=list)
    text: Mapped[str] = mapped_column(Text, default="")
    # ok | no_text (scanned or unreadable) | failed
    text_status: Mapped[str] = mapped_column(String(20), default="ok")
    # Applications created from a library upload: [{"candidate_id": int, "job_id": int}]
    added_to: Mapped[list] = mapped_column(JSON, default=list)
    uploaded_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
