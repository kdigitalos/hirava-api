from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class JobChange(Record):
    """A promotion, transfer, role, manager or salary change for one employee, approved before it takes effect.

    `changes` holds the new job fields (departmentId, jobTitleId, branchId, workLocation, reportsToEmployeeId,
    employmentType); `salary` holds the new payroll assignment. `previous*` snapshot the values being replaced."""
    __tablename__ = "job_changes"
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    change_type: Mapped[str] = mapped_column(String(30))
    effective_date: Mapped[date] = mapped_column(Date, index=True)
    changes: Mapped[dict] = mapped_column(JSON, default=dict)
    previous: Mapped[dict] = mapped_column(JSON, default=dict)
    salary: Mapped[dict | None] = mapped_column(JSON)
    previous_salary: Mapped[dict | None] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(Text)
    # pending -> approved -> applied; rejected or cancelled end it.
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    requested_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)
    self_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
