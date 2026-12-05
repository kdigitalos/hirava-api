from datetime import date, datetime, time

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, JSON, String, Text, Time, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class Shift(Record):
    """Working hours for a shift. An end time before the start time means the shift runs past midnight."""
    __tablename__ = "shifts"
    __table_args__ = (UniqueConstraint("customer_id", "code"),)
    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    break_minutes: Mapped[int] = mapped_column(Integer, default=60)
    grace_minutes: Mapped[int] = mapped_column(Integer, default=15)
    half_day_minutes: Mapped[int] = mapped_column(Integer, default=240)
    # Extra time beyond the shift only counts as overtime once it passes this many minutes.
    overtime_after_minutes: Mapped[int] = mapped_column(Integer, default=30)
    # Weekday numbers with Monday = 0.
    weekly_offs: Mapped[list] = mapped_column(JSON, default=lambda: [5, 6])
    color: Mapped[str] = mapped_column(String(9), default="#6366F1")
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ShiftAssignment(Record):
    """An employee works a shift from start_date until end_date (open-ended when empty). Later assignments win."""
    __tablename__ = "shift_assignments"
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    shift_id: Mapped[str] = mapped_column(ForeignKey("shifts.id"), index=True)
    start_date: Mapped[date] = mapped_column(Date, index=True)
    end_date: Mapped[date | None] = mapped_column(Date)
    assigned_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class OvertimeRequest(Record):
    """Overtime an employee claims for a working day, approved by their manager or HR."""
    __tablename__ = "overtime_requests"
    __table_args__ = (UniqueConstraint("customer_id", "employee_id", "work_date"),)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    work_date: Mapped[date] = mapped_column(Date, index=True)
    minutes: Mapped[int] = mapped_column(Integer)
    # Overtime the attendance record supports, captured when the request was made.
    recorded_minutes: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_minutes: Mapped[int | None] = mapped_column(Integer)
    decision_note: Mapped[str | None] = mapped_column(Text)
