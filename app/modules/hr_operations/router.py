"""Day-to-day HR operations: holidays, announcements, attendance corrections, leave accrual and
bulk employee import."""
import csv
import io
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

from fastapi import Depends, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter, CompatibilityRoute
from app.core.imported_identity import linked_employee
from app.core.notifications import employee_notification
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from app.data.imported import dto, table
from app.modules.hr_operations.models import AttendanceCorrection, LeaveAccrualRun
from app.modules.hr_operations.service import as_date, balance_row, year_month
from app.modules.workforce.attendance_time import IST
from app.modules.workforce.imported_assets import insert, now
from app.modules.workforce.imported_leave import output
from app.modules.workforce.imported_organization import update

class ImportRoute(CompatibilityRoute):
    max_body_bytes = 2 * 1024 * 1024 + 65536


router = APIRouter(prefix="/api/hr-operations", tags=["HR operations"], route_class=ImportRoute)
staff = require("hr", "employee", "manager", module="hrms")
hr = require("hr", module="hrms")
WORKING = ("ACTIVE", "PROBATION", "ON_LEAVE")


# ---------------- Holidays ----------------
class HolidayInput(Input):
    name: str = Field(min_length=2, max_length=200)
    date: date


@router.get("/holidays")
def holidays(year: int = 0, user=Depends(staff), db=Depends(get_db)):
    year = year or utcnow().year
    tbl = table(db, "PublicHoliday")
    rows = db.execute(select(tbl).where(tbl.c.date >= date(year, 1, 1), tbl.c.date <= date(year, 12, 31))
                      .order_by(tbl.c.date)).mappings().all()
    return output([{"id": row[tbl.c.id], "name": row[tbl.c.name], "date": as_date(row[tbl.c.date]).isoformat()} for row in rows])


@router.post("/holidays", status_code=201)
def add_holiday(body: HolidayInput, user=Depends(hr), db=Depends(get_db)):
    tbl = table(db, "PublicHoliday")
    if db.scalar(select(tbl.c.id).where(tbl.c.date == body.date).limit(1)):
        raise HTTPException(409, "A holiday already exists on this date")
    row = insert(db, "PublicHoliday", {"name": body.name, "date": body.date})
    return {"id": row["id"], "name": row["name"], "date": body.date.isoformat()}


@router.delete("/holidays/{holiday_id}", status_code=204)
def remove_holiday(holiday_id: str, user=Depends(hr), db=Depends(get_db)):
    tbl = table(db, "PublicHoliday")
    if not db.execute(tbl.delete().where(tbl.c.id == holiday_id)).rowcount:
        raise HTTPException(404, "Holiday not found")
    return Response(status_code=204)


# ---------------- Announcements ----------------
class AnnouncementInput(Input):
    title: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=3, max_length=5000)
    tag: str = Field(default="General", min_length=2, max_length=50)
    department: str | None = Field(default=None, max_length=200)


class AnnouncementPatch(Input):
    isActive: bool


@router.get("/announcements")
def announcements(user=Depends(hr), db=Depends(get_db)):
    tbl = table(db, "Announcement")
    return output([dto(tbl, row) for row in db.execute(select(tbl).order_by(tbl.c.publishedAt.desc()).limit(200)).mappings()])


@router.post("/announcements", status_code=201)
def publish_announcement(body: AnnouncementInput, user=Depends(hr), db=Depends(get_db)):
    return output(insert(db, "Announcement", {**body.model_dump(), "department": body.department or None,
                                              "isActive": True, "publishedAt": now()}))


@router.patch("/announcements/{announcement_id}")
def toggle_announcement(announcement_id: str, body: AnnouncementPatch, user=Depends(hr), db=Depends(get_db)):
    return output(update(db, "Announcement", announcement_id, {"isActive": body.isActive}))


@router.delete("/announcements/{announcement_id}", status_code=204)
def delete_announcement(announcement_id: str, user=Depends(hr), db=Depends(get_db)):
    tbl = table(db, "Announcement")
    if not db.execute(tbl.delete().where(tbl.c.id == announcement_id)).rowcount:
        raise HTTPException(404, "Announcement not found")
    return Response(status_code=204)


# ---------------- Attendance corrections ----------------
class CorrectionInput(Input):
    work_date: date
    check_in: time
    check_out: time | None = None
    reason: str = Field(min_length=5, max_length=1000)


class Decision(Input):
    approve: bool
    note: str = Field(default="", max_length=1000)


def ist_instant(day, moment):
    return datetime.combine(day, moment, tzinfo=IST).astimezone(timezone.utc)


def correction_view(db, row):
    employee = table(db, "Employee")
    person = db.execute(select(employee.c.firstName, employee.c.lastName, employee.c.employeeCode)
                        .where(employee.c.id == row.employee_id)).mappings().first()
    return {**view(row), "employee": {"name": f"{person['firstName']} {person['lastName']}".strip(),
                                      "employeeCode": person["employeeCode"]} if person else None}


@router.post("/attendance-corrections", status_code=201)
def request_correction(body: CorrectionInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    own = linked_employee(db, user)
    today = datetime.now(IST).date()
    if body.work_date > today or body.work_date < today - timedelta(days=31):
        raise HTTPException(422, "Corrections can be requested for the last 31 days only")
    if body.check_out is not None and body.check_out <= body.check_in:
        raise HTTPException(422, "Check-out must be after check-in")
    if db.scalar(select(AttendanceCorrection.id).where(
            AttendanceCorrection.customer_id == user.customer_id, AttendanceCorrection.employee_id == own["id"],
            AttendanceCorrection.work_date == body.work_date, AttendanceCorrection.status == "pending").limit(1)):
        raise HTTPException(409, "A correction for this date is already waiting for approval")
    row = AttendanceCorrection(customer_id=user.customer_id, employee_id=own["id"], requested_by=user.id,
                               work_date=body.work_date, check_in=ist_instant(body.work_date, body.check_in),
                               check_out=ist_instant(body.work_date, body.check_out) if body.check_out else None,
                               reason=body.reason)
    db.add(row)
    audit(db, user, "attendance.correction_requested", row, request)
    return correction_view(db, row)


def reviewable(db, user, row):
    """HR reviews any request; a reporting manager reviews direct reports; nobody reviews their own."""
    own = linked_employee(db, user, required=False)
    if own and own["id"] == row.employee_id:
        return False
    if has_role(user, "hr", "admin"):
        return True
    employee = table(db, "Employee")
    manager = db.scalar(select(employee.c.reportsToEmployeeId).where(employee.c.id == row.employee_id))
    return bool(own and manager == own["id"])


@router.get("/attendance-corrections")
def corrections(scope: Literal["mine", "team", "all"] = "mine", user=Depends(staff), db=Depends(get_db)):
    query = select(AttendanceCorrection).where(AttendanceCorrection.customer_id == user.customer_id)
    own = linked_employee(db, user, required=False)
    if scope == "mine":
        if not own:
            return []
        query = query.where(AttendanceCorrection.employee_id == own["id"])
    elif scope == "team":
        if not own:
            return []
        employee = table(db, "Employee")
        query = query.where(AttendanceCorrection.employee_id.in_(
            select(employee.c.id).where(employee.c.reportsToEmployeeId == own["id"], employee.c.id != own["id"])))
    elif not has_role(user, "hr", "admin"):
        raise HTTPException(403, "Only HR can view all correction requests")
    rows = db.scalars(query.order_by(AttendanceCorrection.created_at.desc()).limit(200)).all()
    return [correction_view(db, row) for row in rows]


@router.post("/attendance-corrections/{correction_id}/decision")
def decide_correction(correction_id: str, body: Decision, request: Request, user=Depends(staff), db=Depends(get_db)):
    row = find(db, AttendanceCorrection, correction_id, user.customer_id, lock=True)
    if not reviewable(db, user, row):
        raise HTTPException(403, "Only HR or the employee's reporting manager can decide this request")
    from app.modules.approvals.service import rules
    if rules(db, user.customer_id).attendance_corrections.approver == "hr_only" and not has_role(user, "hr", "admin"):
        raise HTTPException(403, "In this company HR decides attendance corrections")
    if row.status != "pending":
        raise HTTPException(409, "This correction has already been decided")
    if not body.approve and len(body.note.strip()) < 3:
        raise HTTPException(422, "Give a reason when rejecting a correction")
    row.status = "approved" if body.approve else "rejected"
    row.decided_by, row.decided_at, row.decision_note = user.id, utcnow(), body.note.strip() or None
    if body.approve:
        records = table(db, "AttendanceRecord")
        values = {"checkIn": row.check_in.astimezone(timezone.utc).replace(tzinfo=None),
                  "checkOut": row.check_out.astimezone(timezone.utc).replace(tzinfo=None) if row.check_out else None}
        existing = db.execute(select(records.c.id).where(records.c.employeeId == row.employee_id,
                                                         records.c.workDate == row.work_date).with_for_update()).first()
        if existing:
            update(db, "AttendanceRecord", existing[0], values)
        else:
            insert(db, "AttendanceRecord", {"employeeId": row.employee_id, "workDate": row.work_date, **values})
    audit(db, user, f"attendance.correction_{row.status}", row, request)
    employee_notification(db, user, row.employee_id,
                          f"Your attendance correction for {row.work_date:%d %b %Y} was {row.status}.",
                          "/HRMS/Employee/leaves-management")
    return correction_view(db, row)


# ---------------- Leave accrual ----------------
class MonthlyAccrual(Input):
    period: str = Field(pattern=r"^\d{4}-\d{2}$")


class CarryForward(Input):
    from_year: int = Field(ge=2000, le=2100)
    max_days: float = Field(ge=0, le=366, allow_inf_nan=False)


def record_run(db, user, kind, period, employees, details, request):
    run = LeaveAccrualRun(customer_id=user.customer_id, kind=kind, period=period, run_by=user.id,
                          employees=employees, details=details)
    db.add(run)
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        raise HTTPException(409, "This accrual period has already been processed") from None
    audit(db, user, f"leave.{kind}_run", run, request, period=period, employees=employees)
    return view(run)


def credit(db, employee_id, leave_type_id, year, days):
    row = balance_row(db, employee_id, leave_type_id, year)
    balances = table(db, "LeaveBalance")
    if row is None:
        insert(db, "LeaveBalance", {"employeeId": employee_id, "leaveTypeId": leave_type_id, "year": year, "balanceDays": round(days, 2)})
    else:
        update(db, "LeaveBalance", row[balances.c.id], {"balanceDays": round(float(row[balances.c.balanceDays]) + days, 2)})


@router.get("/leave-accrual/runs")
def accrual_runs(user=Depends(hr), db=Depends(get_db)):
    return [view(row) for row in db.scalars(select(LeaveAccrualRun).where(LeaveAccrualRun.customer_id == user.customer_id)
                                            .order_by(LeaveAccrualRun.created_at.desc()).limit(60))]


@router.post("/leave-accrual/monthly", status_code=201)
def monthly_accrual(body: MonthlyAccrual, request: Request, user=Depends(hr), db=Depends(get_db)):
    """Credit one twelfth of each leave type's yearly entitlement to every working employee."""
    first = year_month(body.period)
    last = first.replace(day=monthrange(first.year, first.month)[1])
    if first > datetime.now(IST).date():
        raise HTTPException(422, "Future months cannot be accrued")
    types, employees = table(db, "LeaveType"), table(db, "Employee")
    entitlements = [(row[types.c.id], row[types.c.name], row[types.c.daysPerYear] / 12)
                    for row in db.execute(select(types).where(types.c.daysPerYear > 0)).mappings()]
    if not entitlements:
        raise HTTPException(422, "Set days per year on at least one leave type before running accrual")
    people = [row[0] for row in db.execute(select(employees.c.id).where(
        employees.c.status.in_(WORKING), (employees.c.hireDate.is_(None)) | (employees.c.hireDate <= last)))]
    run = record_run(db, user, "monthly", body.period, len(people),
                     {"credits": {name: round(days, 2) for _, name, days in entitlements}}, request)
    for employee_id in people:
        for type_id, _, days in entitlements:
            credit(db, employee_id, type_id, first.year, days)
    return run


@router.post("/leave-accrual/carry-forward", status_code=201)
def carry_forward(body: CarryForward, request: Request, user=Depends(hr), db=Depends(get_db)):
    """Move unused balance into the next year, up to a cap per leave type and employee."""
    if body.from_year >= datetime.now(IST).year + 1:
        raise HTTPException(422, "Only a completed or current year can be carried forward")
    balances = table(db, "LeaveBalance")
    rows = db.execute(select(balances).where(balances.c.year == body.from_year, balances.c.balanceDays > 0)).mappings().all()
    carried = [(row[balances.c.employeeId], row[balances.c.leaveTypeId], min(float(row[balances.c.balanceDays]), body.max_days)) for row in rows]
    run = record_run(db, user, "carry_forward", str(body.from_year), len({row[0] for row in carried}),
                     {"max_days": body.max_days, "to_year": body.from_year + 1}, request)
    for employee_id, type_id, days in carried:
        if days > 0:
            credit(db, employee_id, type_id, body.from_year + 1, days)
    return run


# ---------------- Bulk employee import ----------------
COLUMNS = ("employeeCode", "firstName", "lastName", "email", "phone", "hireDate", "status", "department", "jobTitle", "reportsToEmployeeCode")
STATUSES = ("ACTIVE", "PROBATION", "ON_LEAVE")


def lookup(db, model, column="name"):
    tbl = table(db, model)
    return {str(row[1]).strip().casefold(): row[0] for row in db.execute(select(tbl.c.id, tbl.c[column]))}


@router.get("/employees/import-template")
def import_template(user=Depends(hr)):
    sample = "EMP-101,Asha,Rao,asha.rao@example.com,+919800000001,2026-11-01,PROBATION,Engineering,Software Engineer,\n"
    return Response(",".join(COLUMNS) + "\n" + sample, media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="employee-import-template.csv"'})


@router.post("/employees/import")
async def import_employees(request: Request, file: UploadFile = File(...), dry_run: bool = Form(True),
                           user=Depends(hr), db=Depends(get_db)):
    """Validate every row first; save nothing unless the whole file is valid."""
    raw = await file.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise HTTPException(422, "The import file must be 2 MB or smaller")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error):
        raise HTTPException(422, "Upload a UTF-8 CSV file made from the template") from None
    missing = [column for column in ("employeeCode", "firstName", "lastName") if column not in (reader.fieldnames or [])]
    if missing:
        raise HTTPException(422, f"Missing column(s): {', '.join(missing)}. Download the template to see the expected columns.")
    if not rows or len(rows) > 1000:
        raise HTTPException(422, "The file must contain between 1 and 1000 employees")
    employees = table(db, "Employee")
    existing_codes = {str(code).casefold(): employee_id for employee_id, code in db.execute(select(employees.c.id, employees.c.employeeCode))}
    existing_emails = {str(email).casefold() for (email,) in db.execute(select(employees.c.email).where(employees.c.email.is_not(None)))}
    departments, titles = lookup(db, "Department"), lookup(db, "JobTitle")
    file_codes = [str(row.get("employeeCode") or "").strip().casefold() for row in rows]
    problems, prepared = [], []
    for number, row in enumerate(rows, start=2):
        value = {key: str(row.get(key) or "").strip() for key in COLUMNS}
        errors = []
        if not value["employeeCode"] or not value["firstName"] or not value["lastName"]:
            errors.append("employeeCode, firstName and lastName are required")
        code = value["employeeCode"].casefold()
        if code and (code in existing_codes or file_codes.count(code) > 1):
            errors.append(f"employee code {value['employeeCode']} is already used")
        email = value["email"].casefold()
        if email and ("@" not in email or email in existing_emails or [r.get("email", "").strip().casefold() for r in rows].count(email) > 1):
            errors.append(f"email {value['email']} is invalid or already used")
        hire = None
        if value["hireDate"]:
            try:
                hire = date.fromisoformat(value["hireDate"])
            except ValueError:
                errors.append("hireDate must be YYYY-MM-DD")
        status = (value["status"] or "ACTIVE").upper()
        if status not in STATUSES:
            errors.append(f"status must be one of {', '.join(STATUSES)}")
        if value["department"] and value["department"].casefold() not in departments:
            errors.append(f"department '{value['department']}' does not exist")
        if value["jobTitle"] and value["jobTitle"].casefold() not in titles:
            errors.append(f"job title '{value['jobTitle']}' does not exist")
        manager = value["reportsToEmployeeCode"].casefold()
        if manager and manager not in existing_codes and manager not in file_codes:
            errors.append(f"manager code {value['reportsToEmployeeCode']} was not found")
        if manager and manager == code:
            errors.append("an employee cannot report to themselves")
        if errors:
            problems.append({"row": number, "employeeCode": value["employeeCode"], "errors": errors})
        prepared.append((value, status, hire, manager))
    if problems:
        raise HTTPException(422, {"message": f"{len(problems)} row(s) need fixing. Nothing was saved.", "rows": problems[:200]})
    if dry_run:
        return {"valid": True, "employees": len(prepared), "saved": False}
    created = {}
    for value, status, hire, _ in prepared:
        record = insert(db, "Employee", {
            "employeeCode": value["employeeCode"], "firstName": value["firstName"], "lastName": value["lastName"],
            "email": value["email"] or None, "phone": value["phone"] or None, "hireDate": hire, "status": status, "orgSortOrder": 0,
            "departmentId": departments.get(value["department"].casefold()), "jobTitleId": titles.get(value["jobTitle"].casefold())})
        created[value["employeeCode"].casefold()] = record["id"]
    for value, _, _, manager in prepared:
        if manager:
            update(db, "Employee", created[value["employeeCode"].casefold()], {"reportsToEmployeeId": created.get(manager) or existing_codes[manager]})
    return {"valid": True, "employees": len(created), "saved": True}


# ---------------- Report exports ----------------
REPORTS = {"employees": ("hr",), "leave": ("hr",), "attendance": ("hr",), "claims": ("hr", "finance"), "recruitment": ("hr", "recruiter")}


def safe_cell(value):
    """Spreadsheet-safe text: values starting with a formula character are quoted (CSV injection)."""
    text = "" if value is None else value.isoformat() if isinstance(value, (date, datetime)) else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def csv_response(name, header, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows([[safe_cell(value) for value in row] for row in rows])
    # A UTF-8 byte-order mark lets Excel open names with non-ASCII characters correctly.
    return Response("﻿" + buffer.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}-{datetime.now(IST):%Y-%m-%d}.csv"'})


@router.get("/reports/{kind}")
def export_report(kind: Literal["employees", "leave", "attendance", "claims", "recruitment"], since: date | None = None,
                  until: date | None = None, user=Depends(require("hr", "finance", "recruiter")), db=Depends(get_db)):
    if not has_role(user, "admin", *REPORTS[kind]):
        raise HTTPException(403, "You do not have access to this report")
    until = until or datetime.now(IST).date()
    since = since or until - timedelta(days=30)
    if since > until or (until - since).days > 366:
        raise HTTPException(422, "Choose a date range of up to one year")
    employees = table(db, "Employee")
    names = {row[0]: (row[1], f"{row[2]} {row[3]}".strip()) for row in db.execute(
        select(employees.c.id, employees.c.employeeCode, employees.c.firstName, employees.c.lastName))}
    who = lambda employee_id: names.get(employee_id, ("", ""))
    if kind == "employees":
        department_names = dict(db.execute(select(table(db, "Department").c.id, table(db, "Department").c.name)).all())
        title_names = dict(db.execute(select(table(db, "JobTitle").c.id, table(db, "JobTitle").c.name)).all())
        rows = db.execute(select(employees).order_by(employees.c.employeeCode)).mappings()
        return csv_response("employees", ["Employee code", "First name", "Last name", "Email", "Phone", "Status", "Hire date",
                                          "Department", "Job title", "Reports to"],
                            [[r[employees.c.employeeCode], r[employees.c.firstName], r[employees.c.lastName], r[employees.c.email],
                              r[employees.c.phone], r[employees.c.status], r[employees.c.hireDate],
                              department_names.get(r[employees.c.departmentId], ""), title_names.get(r[employees.c.jobTitleId], ""),
                              who(r[employees.c.reportsToEmployeeId])[1]] for r in rows])
    if kind == "leave":
        requests, types = table(db, "LeaveRequest"), table(db, "LeaveType")
        type_names = dict(db.execute(select(types.c.id, types.c.name)).all())
        rows = db.execute(select(requests).where(requests.c.startDate <= until, requests.c.endDate >= since)
                          .order_by(requests.c.startDate)).mappings()
        return csv_response("leave", ["Employee code", "Employee", "Leave type", "Start", "End", "Status", "Reason"],
                            [[*who(r[requests.c.employeeId]), type_names.get(r[requests.c.leaveTypeId], ""), as_date(r[requests.c.startDate]),
                              as_date(r[requests.c.endDate]), r[requests.c.status], r[requests.c.reason]] for r in rows])
    if kind == "attendance":
        records = table(db, "AttendanceRecord")
        show = lambda value: value.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%H:%M") if value else ""
        rows = db.execute(select(records).where(records.c.workDate >= since, records.c.workDate <= until)
                          .order_by(records.c.workDate, records.c.employeeId)).mappings().all()
        from app.modules.hr_operations.models import PunchLocation, WorkSite
        site_names = {site.id: site.name for site in db.scalars(select(WorkSite).where(WorkSite.customer_id == user.customer_id))}
        punches = db.scalars(select(PunchLocation).where(PunchLocation.customer_id == user.customer_id,
                                                         PunchLocation.attendance_record_id.in_([r[records.c.id] for r in rows]))).all()
        places = {(p.attendance_record_id, p.kind): site_names.get(p.site_id) or (f"{p.latitude:.5f},{p.longitude:.5f}" if p.latitude is not None else "")
                  for p in punches}
        nets = {(p.attendance_record_id, p.kind): (f"Office network ({site_names[p.network_site_id]})" if p.network_site_id in site_names
                                                   else f"Other network {p.ip_address}" if p.ip_address else "") for p in punches}
        return csv_response("attendance", ["Date", "Employee code", "Employee", "Check-in (IST)", "Check-out (IST)", "Hours",
                                           "Check-in location", "Check-out location", "Check-in network", "Check-out network"],
                            [[as_date(r[records.c.workDate]), *who(r[records.c.employeeId]), show(r[records.c.checkIn]), show(r[records.c.checkOut]),
                              round((r[records.c.checkOut] - r[records.c.checkIn]).total_seconds() / 3600, 2) if r[records.c.checkIn] and r[records.c.checkOut] else "",
                              places.get((r[records.c.id], "in"), ""), places.get((r[records.c.id], "out"), ""),
                              nets.get((r[records.c.id], "in"), ""), nets.get((r[records.c.id], "out"), "")]
                             for r in rows])
    if kind == "claims":
        from app.core.models import User
        from app.modules.claims.models import ExpenseClaim
        claims = db.scalars(select(ExpenseClaim).where(ExpenseClaim.customer_id == user.customer_id, ExpenseClaim.status != "draft",
                                                       ExpenseClaim.expense_date >= since, ExpenseClaim.expense_date <= until)
                            .order_by(ExpenseClaim.expense_date)).all()
        people = {row.id: row.name for row in db.scalars(select(User).where(User.customer_id == user.customer_id))}
        return csv_response("claims", ["Expense date", "Requester", "Category", "Type", "Amount", "Currency", "Status", "Payment reference"],
                            [[c.expense_date, people.get(c.requester_id, ""), c.category, c.expense_type, c.amount, c.currency, c.status,
                              c.payment_reference or ""] for c in claims])
    from app.modules.recruiting.models import JobReference, Requisition
    from app.modules.recruiting.public_intake import pipeline_table
    pipeline = pipeline_table(db)
    stages = ("Unassessed", "Shortlisted", "Interviewed", "Selected", "Offered", "Hired", "Rejected", "Withdrawn")
    jobs = db.execute(select(JobReference.id, Requisition.title, Requisition.status).join(Requisition, Requisition.id == JobReference.requisition_id)
                      .where(Requisition.customer_id == user.customer_id).order_by(JobReference.id)).all()
    counts = {}
    for job_id, status, total in db.execute(select(pipeline.c.job_opening_id, pipeline.c.status, func.count())
                                            .group_by(pipeline.c.job_opening_id, pipeline.c.status)).all():
        key = (job_id, (status or "").strip() or "Unassessed")
        counts[key] = counts.get(key, 0) + total
    return csv_response("recruitment-funnel", ["Job ID", "Job title", "Job status", "Total", *stages],
                        [[f"job{job_id:03}", title, status, sum(counts.get((job_id, s), 0) for s in stages),
                          *[counts.get((job_id, s), 0) for s in stages]] for job_id, title, status in jobs])


# ---------------- Work sites (geo-fenced attendance) ----------------
class NetworkInput(Input):
    cidr: str = Field(min_length=3, max_length=50)
    label: str = Field(default="", max_length=80)


def clean_networks(items):
    """Validate HR's office addresses: a single public IP or a range (at most a /16), no duplicates."""
    from app.core.client_ip import network
    cleaned, seen = [], set()
    for item in items:
        try:
            parsed = network(item.cidr)
        except ValueError:
            raise HTTPException(422, f"'{item.cidr}' is not a valid IP address or range (e.g. 49.205.10.4 or 49.205.10.0/28).") from None
        if parsed.is_private or parsed.is_loopback or parsed.is_link_local:
            raise HTTPException(422, f"{item.cidr} is an internal address. Use the office's public IP address "
                                     "(Use my current network fills it in when you are in the office).")
        if str(parsed) not in seen:
            seen.add(str(parsed))
            cleaned.append({"cidr": str(parsed), "label": item.label.strip()})
    return cleaned


class WorkSiteInput(Input):
    name: str = Field(min_length=2, max_length=200)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    radius_m: int = Field(ge=50, le=5000)
    networks: list[NetworkInput] = Field(default_factory=list, max_length=20)


class NetworksInput(Input):
    networks: list[NetworkInput] = Field(max_length=20)


class RuleInput(Input):
    mode: Literal["location", "network", "either", "both"]
    exempt_employee_ids: list[str] = Field(default_factory=list, max_length=2000)


class WorkSiteToggle(Input):
    active: bool


@router.get("/work-sites")
def work_sites(user=Depends(hr), db=Depends(get_db)):
    from app.modules.hr_operations.models import WorkSite
    return [view(row) for row in db.scalars(select(WorkSite).where(WorkSite.customer_id == user.customer_id).order_by(WorkSite.name))]


@router.post("/work-sites", status_code=201)
def add_work_site(body: WorkSiteInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    from app.modules.hr_operations.models import WorkSite
    site = WorkSite(customer_id=user.customer_id, **body.model_dump(exclude={"networks"}), networks=clean_networks(body.networks))
    db.add(site)
    audit(db, user, "attendance.work_site_added", site, request)
    return view(site)


@router.patch("/work-sites/{site_id}")
def toggle_work_site(site_id: str, body: WorkSiteToggle, request: Request, user=Depends(hr), db=Depends(get_db)):
    from app.modules.hr_operations.models import WorkSite
    site = find(db, WorkSite, site_id, user.customer_id, lock=True)
    site.active = body.active
    audit(db, user, "attendance.work_site_" + ("enabled" if body.active else "disabled"), site, request)
    return view(site)


@router.put("/work-sites/{site_id}/networks")
def set_site_networks(site_id: str, body: NetworksInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    from app.modules.hr_operations.models import WorkSite
    site = find(db, WorkSite, site_id, user.customer_id, lock=True)
    site.networks = clean_networks(body.networks)
    audit(db, user, "attendance.work_site_networks_changed", site, request)
    return view(site)


@router.get("/my-network")
def my_network(request: Request, user=Depends(hr), db=Depends(get_db)):
    """The public address this browser reaches us from, so HR in the office can add it with one click."""
    from app.core.client_ip import client_ip, matches
    from app.modules.hr_operations.models import WorkSite
    address = client_ip(request, request.app.state.settings)
    sites = db.scalars(select(WorkSite).where(WorkSite.customer_id == user.customer_id)).all()
    match = next((site.name for site in sites if matches(address, site.networks)), None)
    return {"ip": str(address) if address else None, "public": bool(address and address.is_global), "site": match}


def rule_view(db, user, rule):
    from app.modules.hr_operations.models import WorkSite
    exempt = list(rule.exempt_employee_ids or []) if rule else []
    employees = table(db, "Employee")
    people = {row.id: row for row in db.execute(select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode)
                                                 .where(employees.c.id.in_(exempt))).all()} if exempt else {}
    sites = db.scalars(select(WorkSite).where(WorkSite.customer_id == user.customer_id, WorkSite.active.is_(True))).all()
    return {"mode": rule.mode if rule else "location",
            "exempt": [{"id": i, "name": f"{people[i].firstName} {people[i].lastName}".strip(), "code": people[i].employeeCode}
                       for i in exempt if i in people],
            "active_sites": len(sites), "sites_with_networks": sum(1 for site in sites if site.networks)}


@router.get("/attendance-rule")
def get_attendance_rule(user=Depends(hr), db=Depends(get_db)):
    from app.modules.hr_operations.service import attendance_rule
    return rule_view(db, user, attendance_rule(db, user.customer_id))


@router.put("/attendance-rule")
def set_attendance_rule(body: RuleInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    from app.modules.hr_operations.models import AttendanceRule, WorkSite
    from app.modules.hr_operations.service import attendance_rule
    if body.mode in ("network", "both") and not any(site.networks for site in db.scalars(
            select(WorkSite).where(WorkSite.customer_id == user.customer_id, WorkSite.active.is_(True)))):
        raise HTTPException(422, "Add the office network to an active work site first, so employees can still check in.")
    exempt = list(dict.fromkeys(body.exempt_employee_ids))
    if exempt:
        employees = table(db, "Employee")
        known = set(db.scalars(select(employees.c.id).where(employees.c.id.in_(exempt))))
        if missing := [i for i in exempt if i not in known]:
            raise HTTPException(422, f"Unknown employee: {missing[0]}")
    rule = attendance_rule(db, user.customer_id)
    if rule is None:
        rule = AttendanceRule(customer_id=user.customer_id)
        db.add(rule)
    rule.mode, rule.exempt_employee_ids, rule.updated_by = body.mode, exempt, user.id
    db.flush()
    audit(db, user, "attendance.check_in_rule_changed", rule, request)
    return rule_view(db, user, rule)
