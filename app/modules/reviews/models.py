from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, JSON, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class ReviewCycle(Record):
    """A performance review round with self, peer, direct-report and manager feedback (360 degree)."""
    __tablename__ = "review_cycles"
    name: Mapped[str] = mapped_column(String(160))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    feedback_due: Mapped[date] = mapped_column(Date)
    manager_due: Mapped[date] = mapped_column(Date)
    # [{"id", "title", "description"}] rated 1-5 with an optional comment.
    questions: Mapped[list] = mapped_column(JSON)
    min_peers: Mapped[int] = mapped_column(Integer, default=3)
    max_peers: Mapped[int] = mapped_column(Integer, default=5)
    include_direct_reports: Mapped[bool] = mapped_column(Boolean, default=True)
    # draft -> active -> closed; results are visible to employees once released.
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class ReviewParticipant(Record):
    """One employee being reviewed in a cycle."""
    __tablename__ = "review_participants"
    __table_args__ = (UniqueConstraint("cycle_id", "employee_id"),)
    cycle_id: Mapped[str] = mapped_column(ForeignKey("review_cycles.id"), index=True)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    manager_employee_id: Mapped[str | None] = mapped_column(String(100), index=True)
    status: Mapped[str] = mapped_column(String(20), default="in_progress")
    final_rating: Mapped[float | None] = mapped_column(Numeric(3, 2))
    manager_summary: Mapped[str | None] = mapped_column(Text)
    finalized_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReviewRequest(Record):
    """Feedback one person gives about a participant: self, manager, peer or direct report."""
    __tablename__ = "review_requests"
    __table_args__ = (UniqueConstraint("participant_id", "reviewer_employee_id", "relation"),)
    cycle_id: Mapped[str] = mapped_column(ForeignKey("review_cycles.id"), index=True)
    participant_id: Mapped[str] = mapped_column(ForeignKey("review_participants.id"), index=True)
    reviewer_employee_id: Mapped[str] = mapped_column(String(100), index=True)
    relation: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    # {question_id: {"rating": 1-5, "comment": str}}
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decline_reason: Mapped[str | None] = mapped_column(Text)
    nominated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
