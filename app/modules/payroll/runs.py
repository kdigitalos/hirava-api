"""Monthly payroll runs: calculate, review, approve (maker-checker), publish payslips.

A run covers one month for every working employee or for one pay group. Each employee's payslip is calculated from their
payroll profile, the salary structure in force at the end of the month, approved statutory rules, approved unpaid leave
(loss of pay) and any adjustments the payroll team adds. Nothing is visible to employees until the run is published.
"""
import csv
import io
import re
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import Field
from sqlalchemy import or_, select

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find
from app.data.database import get_db, utcnow
from .engine import CalculationError
from .masters import managers, masked, readers, stored_profile
from .models import EmployeePayrollProfile, PayGroup, PayGroupAssignment, PayrollRun, Payslip
from .pay_groups import structure_in_force
from .run_engine import month_bounds, overlap_days, payslip
from .statutory import effective_rule

router = APIRouter(prefix="/api/payroll", tags=["Payroll runs"])
WORKING = ("ACTIVE", "PROBATION", "ON_LEAVE", "NOTICE_PERIOD")
# Leave types whose approved days are unpaid (loss of pay).
UNPAID = re.compile(r"unpaid|loss\s*of\s*pay|\blop\b|without\s*pay|\blwp\b", re.I)
Month = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class RunInput(Input):
    month: str = Month
    pay_group_id: str | None = Field(default=None, max_length=36)
    note: str | None = Field(default=None, max_length=1000)


class Adjustment(Input):
    kind: Literal["earning", "deduction"]
    label: str = Field(min_length=2, max_length=80)
    amount: Decimal = Field(gt=0, le=99999999, max_digits=10, decimal_places=2)
    reason: str = Field(min_length=3, max_length=300)


class PayslipPatch(Input):
    lop_days: Decimal | None = Field(default=None, ge=0, le=31, max_digits=4, decimal_places=1)
    clear_lop_override: bool = False
    adjustments: list[Adjustment] | None = Field(default=None, max_length=20)
    note: str | None = Field(default=None, max_length=500)


class Decision(Input):
    note: str | None = Field(default=None, max_length=1000)


def period_of(month):
    year, number = month.split("-")
    return date(int(year), int(number), 1)


def month_label(period):
    return period.strftime("%B %Y")


def financial_year(period):
    start = period.year if period.month >= 4 else period.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def money(value):
    return format(Decimal(value or 0), ".2f")


def run_view(run, slips=None):
    data = {"id": run.id, "month": run.period.strftime("%Y-%m"), "label": month_label(run.period), "pay_group_id": run.pay_group_id,
            "scope_name": run.scope_name, "status": run.status, "totals": run.totals or {}, "note": run.note, "review_note": run.review_note,
            "created_at": run.created_at, "calculated_at": run.calculated_at, "submitted_at": run.submitted_at, "approved_at": run.approved_at,
            "self_approved": run.self_approved, "published_at": run.published_at, "version": run.version}
    if slips is not None:
        data["payslips"] = [slip_view(s) for s in slips]
    return data


def slip_view(slip, run=None):
    data = {"id": slip.id, "run_id": slip.run_id, "employee_id": slip.employee_id, "employee_code": slip.employee_code,
            "employee_name": slip.employee_name, "status": slip.status, "exclusion_reason": slip.exclusion_reason,
            "days_in_period": float(slip.days_in_period), "employed_days": float(slip.employed_days),
            "lop_days_auto": float(slip.lop_days_auto), "lop_days_manual": None if slip.lop_days_manual is None else float(slip.lop_days_manual),
            "paid_days": float(slip.paid_days), "structure_code": slip.structure_code, "structure_name": slip.structure_name,
            "structure_effective_from": slip.structure_effective_from, "tax_regime": slip.tax_regime, "lines": slip.lines or [],
            "adjustments": slip.adjustments or [], "full_gross": money(slip.full_gross), "gross": money(slip.gross),
            "deductions": money(slip.deductions), "reimbursements": money(slip.reimbursements),
            "employer_contributions": money(slip.employer_contributions), "net_pay": money(slip.net_pay),
            "warnings": slip.warnings or [], "payment": slip.payment or {}, "note": slip.note}
    if run is not None:
        data.update(month=run.period.strftime("%Y-%m"), label=month_label(run.period), published_at=run.published_at)
    return data


def run_or_404(db, user, run_id, lock=False):
    return find(db, PayrollRun, run_id, user.customer_id, lock=lock)


def need(run, *statuses):
    if run.status not in statuses:
        raise HTTPException(409, f"This payroll is {run.status.replace('_', ' ')}; that action needs it to be {' or '.join(s.replace('_', ' ') for s in statuses)}.")


# ---- Who is paid -------------------------------------------------------------------------------------------------

def people_in_scope(db, customer_id, period, pay_group_id=None):
    from app.data.imported import table
    first, last = month_bounds(period)
    employees = table(db, "Employee")
    query = select(employees.c.id, employees.c.employeeCode, employees.c.firstName, employees.c.lastName, employees.c.status,
                   employees.c.hireDate, employees.c.terminationDate)
    rows = {r[0]: r for r in db.execute(query).all()}
    if pay_group_id:
        members = db.scalars(select(PayGroupAssignment).where(
            PayGroupAssignment.customer_id == customer_id, PayGroupAssignment.pay_group_id == pay_group_id,
            PayGroupAssignment.start_date <= last, or_(PayGroupAssignment.end_date.is_(None), PayGroupAssignment.end_date >= first)))
        ids = {m.employee_id for m in members}
    else:
        ids = set(rows)
    people = []
    for employee_id in ids:
        row = rows.get(employee_id)
        if row is None:
            continue
        hired = as_date(row[5])
        left = as_date(row[6])
        if hired and hired > last:
            continue
        if left and left < first:
            continue
        if not left and str(row[4] or "").upper() not in WORKING:
            continue
        people.append({"id": employee_id, "code": row[1], "name": f"{row[2] or ''} {row[3] or ''}".strip() or "Employee",
                       "hire_date": hired, "termination_date": left})
    return sorted(people, key=lambda p: (p["name"].lower(), p["id"]))


def as_date(value):
    if value is None:
        return None
    return value.date() if hasattr(value, "date") and not isinstance(value, date) else value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def unpaid_leave_days(db, period):
    """Approved unpaid leave per employee in the month (calendar days)."""
    from app.data.imported import has_table, table
    requests, types = table(db, "LeaveRequest"), table(db, "LeaveType")
    if not (has_table(db, requests) and has_table(db, types)):
        return {}
    first, last = month_bounds(period)
    unpaid = {r[0] for r in db.execute(select(types.c.id, types.c.name)).all() if UNPAID.search(r[1] or "")}
    if not unpaid:
        return {}
    days = {}
    rows = db.execute(select(requests.c.employeeId, requests.c.startDate, requests.c.endDate).where(
        requests.c.leaveTypeId.in_(unpaid), requests.c.status == "APPROVED")).all()
    for employee_id, start, end in rows:
        start, end = as_date(start), as_date(end)
        if start and end and start <= last and end >= first:
            days[employee_id] = days.get(employee_id, 0) + overlap_days(period, start, end)
    return days


def tax_choice(db, customer_id, employee_id, period):
    from app.modules.tax.models import TaxDeclaration
    row = db.scalar(select(TaxDeclaration).where(TaxDeclaration.customer_id == customer_id, TaxDeclaration.employee_id == employee_id,
                                                 TaxDeclaration.financial_year == financial_year(period)))
    if not row or row.status == "draft" or row.regime not in ("old", "new"):
        return "new", Decimal(0)
    approved = sum((Decimal(str(item.get("approved") or 0)) for item in (row.items or []) if isinstance(item, dict)), Decimal(0)) \
        if row.status == "verified" else Decimal(0)
    return row.regime, approved


# ---- Calculation ---------------------------------------------------------------------------------------------------

def calculate_slip(db, customer_id, run, person, slip, lop_auto):
    first, last = month_bounds(run.period)
    slip.employee_code, slip.employee_name = person["code"], person["name"]
    slip.lop_days_auto = Decimal(lop_auto)
    profile = stored_profile(db, customer_id, person["id"])

    def exclude(reason):
        slip.status, slip.exclusion_reason = "excluded", reason
        slip.lines, slip.warnings = [], []
        for field in ("full_gross", "gross", "deductions", "reimbursements", "employer_contributions", "net_pay", "paid_days"):
            setattr(slip, field, Decimal(0))
        return slip

    if profile is None:
        return exclude("Payroll profile not set up")
    if not profile.structure_code:
        return exclude("No salary structure assigned")
    if profile.pay_amount is None:
        return exclude("Salary amount missing")
    structure = structure_in_force(db, customer_id, profile.structure_code, last)
    if structure is None:
        return exclude(f"Salary structure {profile.structure_code} has no version in force on {last.isoformat()}")
    state = profile.pt_state or profile.state
    rules = {}
    for kind in ("PF", "ESI"):
        rule = effective_rule(db, customer_id, kind, last)
        rules[kind] = rule.params if rule else None
    for kind in ("PT", "LWF"):
        rule = effective_rule(db, customer_id, kind, last, state=state) if state else None
        rules[kind] = rule.params if rule else None
    regime, declared = tax_choice(db, customer_id, person["id"], run.period)
    rule = effective_rule(db, customer_id, "TDS", last, regime=regime)
    rules["TDS"] = rule.params if rule else None
    policy_rule = effective_rule(db, customer_id, "PAYROLL_POLICY", last)
    lop = slip.lop_days_manual if slip.lop_days_manual is not None else slip.lop_days_auto
    try:
        result = payslip(period=run.period, components=structure.components, profile=profile, structure=structure,
                         hire_date=person["hire_date"], termination_date=person["termination_date"], lop_days=lop,
                         policy=policy_rule.params if policy_rule else None, rules=rules, regime=regime, declared_deductions=declared,
                         adjustments=slip.adjustments or [])
    except CalculationError as exc:
        return exclude(f"Salary could not be calculated: {exc}")
    slip.status, slip.exclusion_reason = "ready", None
    slip.structure_code, slip.structure_name, slip.structure_effective_from = structure.code, structure.name, structure.effective_from
    slip.tax_regime = regime
    slip.days_in_period, slip.employed_days, slip.paid_days = result["days_in_period"], result["employed_days"], result["paid_days"]
    slip.lines, slip.warnings = result["lines"], result["warnings"]
    for field in ("full_gross", "gross", "deductions", "reimbursements", "employer_contributions", "net_pay"):
        setattr(slip, field, result[field])
    slip.payment = {"bank_name": profile.bank_name, "account": masked(profile.bank_account), "ifsc": profile.ifsc,
                    "pan": masked(profile.pan), "uan": masked(profile.uan), "state": state}
    if not (profile.bank_account and profile.ifsc):
        slip.warnings = [*slip.warnings, "Bank account or IFSC missing"]
    return slip


def totals(slips):
    ready = [s for s in slips if s.status == "ready"]
    total = lambda field: money(sum((getattr(s, field) for s in ready), Decimal(0)))
    return {"employees": len(ready), "excluded": len(slips) - len(ready), "gross": total("gross"), "deductions": total("deductions"),
            "reimbursements": total("reimbursements"), "employer_contributions": total("employer_contributions"), "net_pay": total("net_pay"),
            "employer_cost": money(sum((s.gross + s.employer_contributions for s in ready), Decimal(0))),
            "lop_days": float(sum((s.lop_days_manual if s.lop_days_manual is not None else s.lop_days_auto for s in ready), Decimal(0))),
            "with_warnings": sum(1 for s in ready if s.warnings)}


def slips_of(db, run):
    return db.scalars(select(Payslip).where(Payslip.run_id == run.id).order_by(Payslip.employee_name)).all()


def recalculate(db, customer_id, run):
    """(Re)build every payslip of a draft run. Manual loss-of-pay overrides and adjustments are kept."""
    people = people_in_scope(db, customer_id, run.period, run.pay_group_id)
    lop = unpaid_leave_days(db, run.period)
    existing = {s.employee_id: s for s in slips_of(db, run)}
    keep = set()
    for person in people:
        slip = existing.get(person["id"]) or Payslip(customer_id=customer_id, run_id=run.id, employee_id=person["id"],
                                                     employee_name=person["name"], adjustments=[], payment={})
        if slip.id is None:
            db.add(slip)
        calculate_slip(db, customer_id, run, person, slip, lop.get(person["id"], 0))
        keep.add(person["id"])
    for employee_id, slip in existing.items():
        if employee_id not in keep:
            db.delete(slip)
    db.flush()
    run.totals, run.calculated_at = totals(slips_of(db, run)), utcnow()
    db.flush()


# ---- Endpoints -----------------------------------------------------------------------------------------------------

@router.get("/runs")
def runs(user=Depends(readers), db=Depends(get_db)):
    rows = db.scalars(select(PayrollRun).where(PayrollRun.customer_id == user.customer_id)
                      .order_by(PayrollRun.period.desc(), PayrollRun.created_at.desc())).all()
    groups = {g.id: g.name for g in db.scalars(select(PayGroup).where(PayGroup.customer_id == user.customer_id))}
    return {"runs": [run_view(r) for r in rows], "pay_groups": [{"id": k, "name": v} for k, v in groups.items()]}


@router.post("/runs", status_code=201)
def create_run(body: RunInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    period = period_of(body.month)
    scope = "All employees"
    if body.pay_group_id:
        group = find(db, PayGroup, body.pay_group_id, user.customer_id)
        scope = group.name
    others = db.scalars(select(PayrollRun).where(PayrollRun.customer_id == user.customer_id, PayrollRun.period == period,
                                                 PayrollRun.status != "cancelled").with_for_update()).all()
    for other in others:
        # One run per month for everyone, or one per pay group; an all-employee run cannot overlap a group run.
        if other.pay_group_id == body.pay_group_id or other.pay_group_id is None or body.pay_group_id is None:
            raise HTTPException(409, f"Payroll for {month_label(period)} ({other.scope_name}) already exists. Open it, or cancel it first.")
    run = PayrollRun(customer_id=user.customer_id, period=period, pay_group_id=body.pay_group_id, scope_name=scope, status="draft",
                     totals={}, note=body.note, created_by=user.id, self_approved=False)
    db.add(run)
    db.flush()
    recalculate(db, user.customer_id, run)
    audit(db, user, "payroll.run.created", run, request, month=body.month, scope=scope, totals=run.totals)
    return run_view(run, slips_of(db, run))


@router.get("/runs/{run_id}")
def get_run(run_id: str, user=Depends(readers), db=Depends(get_db)):
    run = run_or_404(db, user, run_id)
    return run_view(run, slips_of(db, run))


@router.post("/runs/{run_id}/recalculate")
def recalculate_run(run_id: str, request: Request, user=Depends(managers), db=Depends(get_db)):
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "draft")
    recalculate(db, user.customer_id, run)
    audit(db, user, "payroll.run.recalculated", run, request, totals=run.totals)
    return run_view(run, slips_of(db, run))


@router.patch("/runs/{run_id}/payslips/{slip_id}")
def update_payslip(run_id: str, slip_id: str, body: PayslipPatch, request: Request, user=Depends(managers), db=Depends(get_db)):
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "draft")
    slip = db.scalar(select(Payslip).where(Payslip.id == slip_id, Payslip.run_id == run.id, Payslip.customer_id == user.customer_id).with_for_update())
    if slip is None:
        raise HTTPException(404, "Payslip not found")
    before = {"lop_days_manual": None if slip.lop_days_manual is None else str(slip.lop_days_manual), "adjustments": slip.adjustments, "note": slip.note}
    if body.clear_lop_override:
        slip.lop_days_manual = None
    elif body.lop_days is not None:
        slip.lop_days_manual = body.lop_days
    if body.adjustments is not None:
        slip.adjustments = [a.model_dump(mode="json") for a in body.adjustments]
    if body.note is not None:
        slip.note = body.note or None
    person = next((p for p in people_in_scope(db, user.customer_id, run.period, run.pay_group_id) if p["id"] == slip.employee_id), None)
    if person is None:
        raise HTTPException(409, "This employee is no longer paid in this run; recalculate the run.")
    calculate_slip(db, user.customer_id, run, person, slip, slip.lop_days_auto)
    db.flush()
    run.totals = totals(slips_of(db, run))
    audit(db, user, "payroll.payslip.adjusted", slip, request, run_id=run.id, employee_id=slip.employee_id, before=before,
          after={"lop_days_manual": None if slip.lop_days_manual is None else str(slip.lop_days_manual), "adjustments": slip.adjustments, "note": slip.note})
    return {"payslip": slip_view(slip), "totals": run.totals}


@router.post("/runs/{run_id}/submit")
def submit_run(run_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    from app.core.notifications import notify_roles
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "draft")
    if not (run.totals or {}).get("employees"):
        raise HTTPException(409, "No employee can be paid in this run yet. Fix the excluded employees first.")
    run.status, run.submitted_by, run.submitted_at, run.review_note = "in_review", user.id, utcnow(), None
    if body.note:
        run.note = body.note
    db.flush()
    audit(db, user, "payroll.run.submitted", run, request, totals=run.totals)
    notify_roles(db, user, ("payroll_manager", "admin"), f"Payroll for {month_label(run.period)} ({run.scope_name}) is waiting for approval.",
                 f"/HRMS/payroll?run={run.id}")
    return run_view(run)


@router.post("/runs/{run_id}/approve")
def approve_run(run_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "in_review")
    own = user.id in (run.created_by, run.submitted_by)
    if own and not has_role(user, "admin"):
        raise HTTPException(403, "A different payroll manager must approve this payroll.")
    run.status, run.approved_by, run.approved_at, run.self_approved = "approved", user.id, utcnow(), own
    run.review_note = body.note
    db.flush()
    audit(db, user, "payroll.run.approved", run, request, self_approved=own, totals=run.totals)
    return run_view(run)


@router.post("/runs/{run_id}/reject")
def reject_run(run_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "in_review", "approved")
    if not (body.note or "").strip():
        raise HTTPException(422, "Say what needs to change.")
    run.status, run.review_note, run.approved_by, run.approved_at, run.self_approved = "draft", body.note, None, None, False
    db.flush()
    audit(db, user, "payroll.run.returned", run, request, note=body.note)
    return run_view(run)


@router.post("/runs/{run_id}/publish")
def publish_run(run_id: str, request: Request, user=Depends(managers), db=Depends(get_db)):
    from app.core.notifications import employee_notification
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "approved")
    run.status, run.published_by, run.published_at = "published", user.id, utcnow()
    db.flush()
    ready = [s for s in slips_of(db, run) if s.status == "ready"]
    for slip in ready:
        employee_notification(db, user, slip.employee_id, f"Your payslip for {month_label(run.period)} is ready.", "/HRMS/Employee/payslips-docs")
    audit(db, user, "payroll.run.published", run, request, payslips=len(ready), totals=run.totals)
    return run_view(run)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    run = run_or_404(db, user, run_id, lock=True)
    need(run, "draft", "in_review")
    run.status, run.review_note = "cancelled", body.note
    db.flush()
    audit(db, user, "payroll.run.cancelled", run, request, note=body.note)
    return run_view(run)


@router.get("/runs/{run_id}/register.csv")
def salary_register(run_id: str, request: Request, user=Depends(readers), db=Depends(get_db)):
    """Salary register for the run: one row per employee with every component (no bank or identity numbers)."""
    run = run_or_404(db, user, run_id)
    slips = [s for s in slips_of(db, run) if s.status == "ready"]
    codes = []
    for slip in slips:
        for line in slip.lines or []:
            key = (line["kind"], line["code"] if line["code"] != "ADJ" else f"ADJ:{line['name']}", line["name"])
            if key not in codes:
                codes.append(key)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Employee code", "Employee", "Paid days", "LOP days", *[f"{name} ({kind.replace('_', ' ')})" for kind, _, name in codes],
                     "Gross", "Deductions", "Reimbursements", "Net pay", "Employer contributions"])
    for slip in slips:
        amounts = {}
        for line in slip.lines or []:
            key = (line["kind"], line["code"] if line["code"] != "ADJ" else f"ADJ:{line['name']}", line["name"])
            amounts[key] = line["amount"]
        lop = slip.lop_days_manual if slip.lop_days_manual is not None else slip.lop_days_auto
        writer.writerow([slip.employee_code or "", slip.employee_name, f"{slip.paid_days:g}", f"{lop:g}",
                         *[amounts.get(key, "") for key in codes], money(slip.gross), money(slip.deductions), money(slip.reimbursements),
                         money(slip.net_pay), money(slip.employer_contributions)])
    audit(db, user, "payroll.run.register_exported", run, request)
    name = f"salary-register-{run.period.strftime('%Y-%m')}.csv"
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


# ---- Employees: their own published payslips -------------------------------------------------------------------------

@router.get("/me/payslips")
def my_payslips(user=Depends(require("employee", "manager", "hr", "finance", "payroll_manager", "recruiter", "interviewer", module="hrms")),
                db=Depends(get_db)):
    own = linked_employee(db, user, required=False)
    if not own:
        return {"employee_linked": False, "payslips": []}
    rows = db.execute(select(Payslip, PayrollRun).join(PayrollRun, PayrollRun.id == Payslip.run_id).where(
        Payslip.customer_id == user.customer_id, Payslip.employee_id == own["id"], Payslip.status == "ready",
        PayrollRun.status == "published").order_by(PayrollRun.period.desc())).all()
    return {"employee_linked": True, "payslips": [slip_view(slip, run) for slip, run in rows]}


@router.get("/me/payslips/{slip_id}")
def my_payslip(slip_id: str, user=Depends(require("employee", "manager", "hr", "finance", "payroll_manager", "recruiter", "interviewer", module="hrms")),
               db=Depends(get_db)):
    own = linked_employee(db, user, required=False)
    row = db.execute(select(Payslip, PayrollRun).join(PayrollRun, PayrollRun.id == Payslip.run_id).where(
        Payslip.id == slip_id, Payslip.customer_id == user.customer_id, PayrollRun.status == "published",
        Payslip.employee_id == (own["id"] if own else "-"))).first()
    if row is None:
        raise HTTPException(404, "Payslip not found")
    return slip_view(row[0], row[1])
