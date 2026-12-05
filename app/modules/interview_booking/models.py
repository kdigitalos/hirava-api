from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class InterviewInvite(Record):
    """Time slots offered to a candidate through a private link; the candidate books one and it becomes the interview."""
    __tablename__ = "interview_invites"
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    job_alias: Mapped[int] = mapped_column(Integer, index=True)
    duration_minutes: Mapped[int] = mapped_column(Integer)
    interviewer_ids: Mapped[list] = mapped_column(JSON)
    # ISO timestamps with timezone, in the order offered.
    slots: Mapped[list] = mapped_column(JSON)
    meeting_platform: Mapped[str] = mapped_column(String(100))
    interview_type: Mapped[str] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(Text)
    link_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # open -> booked; cancelled or expired end it.
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    booked_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    interview_ref: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
