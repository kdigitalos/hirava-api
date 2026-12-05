from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class ApprovalSettings(Record):
    """Company choices for who approves leave, claims, attendance corrections, resignations and job changes."""
    __tablename__ = "approval_settings"
    __table_args__ = (UniqueConstraint("customer_id"),)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LeaveManagerApproval(Record):
    """First step of a two-step leave approval: the reporting manager approved, HR decides next."""
    __tablename__ = "leave_manager_approvals"
    __table_args__ = (UniqueConstraint("customer_id", "leave_request_id"),)
    leave_request_id: Mapped[str] = mapped_column(String(100), index=True)
    approved_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
