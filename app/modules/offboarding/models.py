from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class ExitWorkflow(Record):
    """Native offboarding steps for a retained ExitRequest; the imported exit row is not altered."""
    __tablename__ = "exit_workflows"
    __table_args__ = (UniqueConstraint("customer_id", "exit_request_id"),)
    exit_request_id: Mapped[str] = mapped_column(String(100), index=True)
    manager_status: Mapped[str] = mapped_column(String(20), default="pending")
    manager_note: Mapped[str | None] = mapped_column(Text)
    manager_decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    manager_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    interview: Mapped[dict | None] = mapped_column(JSON)
    interview_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rehire_eligible: Mapped[bool | None] = mapped_column(Boolean)
    rehire_note: Mapped[str | None] = mapped_column(Text)
    access_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_account_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    # Required notice for this exit when HR overrides the employee default.
    notice_days: Mapped[int | None] = mapped_column(Integer)
    # Handover checklist: [{"id", "title", "done"}].
    handover: Mapped[list | None] = mapped_column(JSON)
    # Who filed the exit, and whether HR filed it for the employee (then a second person approves it).
    initiated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    initiated_by_hr: Mapped[bool] = mapped_column(Boolean, default=False)
    hr_decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    hr_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    self_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    # The employee took back their resignation before HR approved it (the exit row is then REJECTED).
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    withdrawal_reason: Mapped[str | None] = mapped_column(Text)


class ClearanceOwner(Record):
    """A person who signs one clearance department (IT, Admin, Finance or HR) for every exit."""
    __tablename__ = "exit_clearance_owners"
    __table_args__ = (UniqueConstraint("customer_id", "department", "user_id"),)
    department: Mapped[str] = mapped_column(String(20), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
