from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class AttendanceCorrection(Record):
    """An employee's request to correct a missed or wrong punch; applied only after approval."""
    __tablename__ = "attendance_corrections"
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    requested_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    work_date: Mapped[date] = mapped_column(Date)
    check_in: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    check_out: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)


class LeaveAccrualRun(Record):
    """One completed monthly accrual or year-end carry-forward; makes each run idempotent."""
    __tablename__ = "leave_accrual_runs"
    __table_args__ = (UniqueConstraint("customer_id", "kind", "period"),)
    kind: Mapped[str] = mapped_column(String(20))
    period: Mapped[str] = mapped_column(String(7))
    run_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    employees: Mapped[int] = mapped_column(Integer)
    details: Mapped[dict] = mapped_column(JSON)


class WorkSite(Record):
    """An office or site; while any active site exists, self-service punches must be within one's radius."""
    __tablename__ = "work_sites"
    name: Mapped[str] = mapped_column(String(200))
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    radius_m: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Office networks: the site's public internet addresses as [{"cidr": "49.205.10.4/32", "label": "Office Wi-Fi"}].
    networks: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)


class AttendanceRule(Record):
    """How self-service punches are verified for the company: location, office network, either one, or both."""
    __tablename__ = "attendance_rules"
    __table_args__ = (UniqueConstraint("customer_id"),)
    mode: Mapped[str] = mapped_column(String(20), default="location")
    # Remote and field staff who may punch from anywhere.
    exempt_employee_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))


class PunchLocation(Record):
    """Where a self-service check-in or check-out happened, as reported by the device."""
    __tablename__ = "punch_locations"
    attendance_record_id: Mapped[str] = mapped_column(String(100), index=True)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    kind: Mapped[str] = mapped_column(String(3))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    accuracy_m: Mapped[float | None] = mapped_column(Float)
    site_id: Mapped[str | None] = mapped_column(ForeignKey("work_sites.id"))
    distance_m: Mapped[float | None] = mapped_column(Float)
    # The public address the punch came from, and the site whose office network it matched (if any).
    ip_address: Mapped[str | None] = mapped_column(String(45))
    network_site_id: Mapped[str | None] = mapped_column(ForeignKey("work_sites.id"))
