"""Shifts, rosters, daily attendance against the shift (late, early, overtime) and overtime approvals."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from app.data.imported import find as find_imported, table
from app.modules.shifts.models import OvertimeRequest, Shift, ShiftAssignment
from app.modules.shifts.service import attendance_rows, shift_for, shift_minutes
from app.modules.workforce.attendance_time import IST

router = APIRouter(prefix="/api/shifts", tags=["Shifts and overtime"])
staff = require("hr", "manager", "employee", "finance", "payroll_manager", module="hrms")
hr = require("hr", module="hrms")


class ShiftInput(Input):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{0,19}$")
    name: str = Field(min_length=2, max_length=120)
    start_time: time
    end_time: time
    break_minutes: int = Field(default=60, ge=0, le=240)
    grace_minutes: int = Field(default=15, ge=0, le=120)
    half_day_minutes: int = Field(default=240, ge=60, le=720)
    overtime_after_minutes: int = Field(default=30, ge=0, le=240)
    weekly_offs: list[int] = Field(default_factory=lambda: [5, 6], max_length=7)
    color: str = Field(default="#6366F1", pattern=r"^#[0-9A-Fa-f]{6}$")
    active: bool = True

    @model_validator(mode="after")
    def sensible(self):
        if self.start_time == self.end_time:
            raise ValueError("Start and end time must differ")
        if any(day not in range(7) for day in self.weekly_offs) or len(set(self.weekly_offs)) != len(self.weekly_offs):
            raise ValueError("Weekly offs must be distinct weekdays (Monday = 0)")
        return self


class AssignmentInput(Input):
    employee_ids: list[str] = Field(min_length=1, max_length=500)
    shift_id: str = Field(min_length=1, max_length=36)
    start_date: date
    end_date: date | None = None

    @model_validator(mode="after")
    def ordered(self):
        if self.end_date and self.end_date < self.start_date:
            raise ValueError("End date must be on or after the start date")
        return self


class OvertimeInput(Input):
    work_date: date
    minutes: int = Field(ge=15, le=16 * 60)
    reason: str = Field(min_length=3, max_length=1000)


class OvertimeDecision(Input):
    approve: bool
    minutes: int | None = Field(default=None, ge=0, le=16 * 60)
    note: str = Field(default="", max_length=1000)


def shift_view(shift):
    data = view(shift)
    data["start_time"], data["end_time"] = shift.start_time.strftime("%H:%M"), shift.end_time.strftime("%H:%M")
    data["working_minutes"] = shift_minutes(shift)
    return data


def today():
    return datetime.now(IST).date()


def people(db, user, scope):
    """Employees this user may see for a scope: own, team (direct reports) or all (HR)."""
    employees = table(db, "Employee")
    own = linked_employee(db, user, required=False)
    query = select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode).where(employees.c.status != "TERMINATED")
    if scope == "all":
        if not has_role(user, "hr", "admin"):
            raise HTTPException(403, "Only HR can see everyone")
    elif scope == "team":
        if not own:
            raise HTTPException(403, "No employee record is linked to your account")
        query = query.where(employees.c.reportsToEmployeeId == own["id"], employees.c.id != own["id"])
    else:
        if not own:
            return {}
        query = query.where(employees.c.id == own["id"])
    return {row[0]: {"id": row[0], "name": f"{row[1]} {row[2]}".strip(), "employeeCode": row[3]}
            for row in db.execute(query.order_by(employees.c.firstName))}


# ---- Shift master and roster ------------------------------------------------------------------------

@router.get("")
def shifts(user=Depends(staff), db=Depends(get_db)):
    return [shift_view(shift) for shift in db.scalars(select(Shift).where(Shift.customer_id == user.customer_id).order_by(Shift.start_time))]


@router.post("", status_code=201)
def create_shift(body: ShiftInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    shift = Shift(customer_id=user.customer_id, **body.model_dump())
    db.add(shift)
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "A shift with this code already exists") from exc
    audit(db, user, "shift.created", shift, request, code=shift.code)
    return shift_view(shift)


@router.put("/{shift_id}")
def update_shift(shift_id: str, body: ShiftInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    shift = find(db, Shift, shift_id, user.customer_id, lock=True)
    if body.code != shift.code and db.scalar(select(Shift.id).where(Shift.customer_id == user.customer_id, Shift.code == body.code)):
        raise HTTPException(409, "A shift with this code already exists")
    for key, value in body.model_dump().items():
        setattr(shift, key, value)
    audit(db, user, "shift.updated", shift, request, code=shift.code)
    return shift_view(shift)


@router.get("/roster")
def roster(on: date | None = None, scope: Literal["all", "team"] = "all", user=Depends(staff), db=Depends(get_db)):
    """Each employee's shift on a day, with the assignment that sets it."""
    day = on or today()
    names = people(db, user, scope)
    shifts_by_id = {}
    result = []
    for employee_id, person in names.items():
        shift = shift_for(db, user.customer_id, employee_id, day)
        if shift is not None:
            shifts_by_id[shift.id] = shift
        assignment = db.scalar(select(ShiftAssignment).where(
            ShiftAssignment.customer_id == user.customer_id, ShiftAssignment.employee_id == employee_id, ShiftAssignment.shift_id == shift.id,
            ShiftAssignment.start_date <= day).order_by(ShiftAssignment.start_date.desc()).limit(1)) if shift else None
        result.append({"employee": person, "shift": shift_view(shift) if shift else None,
                       "from": assignment.start_date if assignment else None, "until": assignment.end_date if assignment else None})
    return {"date": day, "rows": result}


@router.post("/assignments", status_code=201)
def assign(body: AssignmentInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    shift = find(db, Shift, body.shift_id, user.customer_id)
    if not shift.active:
        raise HTTPException(409, "This shift is inactive")
    for employee_id in dict.fromkeys(body.employee_ids):
        employee = find_imported(db, "Employee", employee_id)
        if employee["status"] == "TERMINATED":
            raise HTTPException(409, f"{employee['firstName']} {employee['lastName']} has left")
        db.add(ShiftAssignment(customer_id=user.customer_id, employee_id=employee_id, shift_id=shift.id,
                               start_date=body.start_date, end_date=body.end_date, assigned_by=user.id))
    db.flush()
    audit(db, user, "shift.assigned", shift, request, employees=len(set(body.employee_ids)),
          start_date=body.start_date.isoformat(), end_date=body.end_date.isoformat() if body.end_date else None)
    return {"assigned": len(set(body.employee_ids))}


@router.get("/my-schedule")
def my_schedule(days: int = Query(7, ge=1, le=31), user=Depends(staff), db=Depends(get_db)):
    own = linked_employee(db, user, required=False)
    if not own:
        return []
    start = today()
    result = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        shift = shift_for(db, user.customer_id, own["id"], day)
        result.append({"date": day, "shift": shift_view(shift) if shift else None,
                       "weekly_off": bool(shift and day.weekday() in (shift.weekly_offs or []))})
    return result


# ---- Daily attendance against the shift --------------------------------------------------------------

@router.get("/attendance")
def attendance(start: date, end: date, scope: Literal["self", "team", "all"] = "self", user=Depends(staff), db=Depends(get_db)):
    if end < start or (end - start).days > 31:
        raise HTTPException(422, "Choose a range of up to 31 days")
    names = people(db, user, scope)
    rows = attendance_rows(db, user.customer_id, list(names), start, end) if names else []
    totals = defaultdict(lambda: {"late_days": 0, "late_minutes": 0, "early_days": 0, "overtime_minutes": 0, "half_days": 0, "absent_days": 0})
    for row in rows:
        total = totals[row["employee_id"]]
        total["late_days"] += bool(row["late_minutes"])
        total["late_minutes"] += row["late_minutes"]
        total["early_days"] += bool(row["early_minutes"])
        total["overtime_minutes"] += row["overtime_minutes"]
        total["half_days"] += row["status"] == "half_day"
        total["absent_days"] += row["status"] == "absent"
        row["employee"] = names[row["employee_id"]]
    return {"rows": rows, "summary": [{"employee": names[employee_id], **totals[employee_id]} for employee_id in names]}


# ---- Overtime ---------------------------------------------------------------------------------------

def overtime_view(row, names):
    data = view(row)
    data["employee"] = names.get(row.employee_id)
    return data


@router.get("/overtime/suggestions")
def suggestions(user=Depends(staff), db=Depends(get_db)):
    """Recent days where attendance shows overtime that has not been claimed yet."""
    own = linked_employee(db, user, required=False)
    if not own:
        return []
    end = today() - timedelta(days=1)
    rows = attendance_rows(db, user.customer_id, [own["id"]], end - timedelta(days=30), end)
    claimed = set(db.scalars(select(OvertimeRequest.work_date).where(OvertimeRequest.customer_id == user.customer_id,
                                                                     OvertimeRequest.employee_id == own["id"])))
    return [{"date": row["date"], "overtime_minutes": row["overtime_minutes"], "shift": row["shift"]} for row in rows
            if row["overtime_minutes"] and date.fromisoformat(row["date"]) not in claimed]


@router.post("/overtime", status_code=201)
def request_overtime(body: OvertimeInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    own = linked_employee(db, user)
    if body.work_date >= today() or body.work_date < today() - timedelta(days=45):
        raise HTTPException(422, "Claim overtime for a past day within the last 45 days")
    recorded = attendance_rows(db, user.customer_id, [own["id"]], body.work_date, body.work_date)[0]["overtime_minutes"]
    if body.minutes > recorded:
        raise HTTPException(422, f"Attendance shows {recorded} minutes of overtime on this day")
    row = OvertimeRequest(customer_id=user.customer_id, employee_id=own["id"], owner_id=user.id, work_date=body.work_date,
                          minutes=body.minutes, recorded_minutes=recorded, reason=body.reason, status="pending")
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "Overtime for this day was already claimed") from exc
    audit(db, user, "overtime.requested", row, request, minutes=body.minutes)
    from app.modules.offboarding.service import linked_account, manager_of
    from app.core.notifications import deliver, notify_reviewers
    manager = manager_of(db, find_imported(db, "Employee", own["id"]))
    account = linked_account(db, manager, user.customer_id) if manager else None
    if account is not None:
        deliver(db, user, account.id, f"{user.name} claimed {body.minutes // 60}h {body.minutes % 60}m overtime for {body.work_date:%d %b}.",
                "/HRMS/Employee/team-leave-approvals")
    else:
        notify_reviewers(db, user, f"{user.name} claimed overtime for {body.work_date:%d %b}.", "/HRMS/Admin/AttendanceLeave/shifts")
    return overtime_view(row, people(db, user, "self"))


@router.get("/overtime")
def overtime(scope: Literal["self", "team", "all"] = "self", status: str = Query("", max_length=20), user=Depends(staff), db=Depends(get_db)):
    names = people(db, user, scope)
    query = select(OvertimeRequest).where(OvertimeRequest.customer_id == user.customer_id, OvertimeRequest.employee_id.in_(list(names)))
    if status:
        query = query.where(OvertimeRequest.status == status)
    return [overtime_view(row, names) for row in db.scalars(query.order_by(OvertimeRequest.work_date.desc()).limit(300))]


@router.post("/overtime/{request_id}/decision")
def decide_overtime(request_id: str, body: OvertimeDecision, request: Request, user=Depends(staff), db=Depends(get_db)):
    row = find(db, OvertimeRequest, request_id, user.customer_id, lock=True)
    if row.status != "pending":
        raise HTTPException(409, "This overtime claim has already been decided")
    own = linked_employee(db, user, required=False)
    if own and own["id"] == row.employee_id:
        raise HTTPException(403, "Someone else must decide your overtime")
    employee = find_imported(db, "Employee", row.employee_id)
    team = bool(own and employee["reportsToEmployeeId"] == own["id"])
    from app.modules.approvals.service import rules
    hr_only = rules(db, user.customer_id).overtime.approver == "hr_only"
    if not has_role(user, "hr", "admin") and (hr_only or not team):
        raise HTTPException(403, "In this company HR decides overtime" if hr_only and team else "Only HR or the employee's manager can decide this claim")
    if not body.approve and len(body.note.strip()) < 3:
        raise HTTPException(422, "Give a reason when rejecting overtime")
    minutes = row.minutes if body.minutes is None else body.minutes
    if body.approve and (minutes <= 0 or minutes > row.minutes):
        raise HTTPException(422, "Approved minutes must be between 1 and the claimed minutes")
    row.status, row.decided_by, row.decided_at = ("approved" if body.approve else "rejected"), user.id, utcnow()
    row.approved_minutes, row.decision_note = (minutes if body.approve else None), body.note.strip() or None
    audit(db, user, f"overtime.{row.status}", row, request, minutes=row.approved_minutes)
    if row.owner_id:
        from app.core.notifications import deliver
        deliver(db, user, row.owner_id, f"Your overtime for {row.work_date:%d %b} was {row.status}.", "/HRMS/Employee/leaves-management")
    return overtime_view(row, people(db, user, "all") if has_role(user, "hr", "admin") else people(db, user, "team"))


@router.get("/overtime/summary")
def overtime_summary(month: str = Query(pattern=r"^\d{4}-\d{2}$"), user=Depends(require("hr", "finance", "payroll_manager", module="hrms")),
                     db=Depends(get_db)):
    """Approved overtime per employee for a month, for payroll."""
    first = date.fromisoformat(month + "-01")
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    totals = defaultdict(int)
    for row in db.scalars(select(OvertimeRequest).where(OvertimeRequest.customer_id == user.customer_id, OvertimeRequest.status == "approved",
                                                        OvertimeRequest.work_date >= first, OvertimeRequest.work_date <= last)):
        totals[row.employee_id] += row.approved_minutes or 0
    employees = table(db, "Employee")
    names = {row[0]: {"id": row[0], "name": f"{row[1]} {row[2]}".strip(), "employeeCode": row[3]} for row in db.execute(
        select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode).where(employees.c.id.in_(list(totals))))}
    return [{"employee": names.get(employee_id), "approved_minutes": minutes} for employee_id, minutes in sorted(totals.items())]
