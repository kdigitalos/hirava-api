"""Promotions, transfers, role and manager changes and salary revisions.

HR (or a manager for their own team) raises a change with an effective date; a different person approves it.
Salary is visible to and approved by Finance, Payroll Managers and administrators only. Approved changes are
applied on their effective date and recorded in the employee's career history."""
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request, Response
from pydantic import Field, model_validator
from sqlalchemy import select

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.core.business_time import company_today
from app.data.database import get_db, utcnow
from app.data.imported import find as find_imported, table
from app.modules.job_changes.models import JobChange
from app.modules.job_changes.service import (JOB_FIELDS, TYPE_LABELS, apply_change, apply_due, check_references, current_job,
                                             current_salary, field_label, labels, sees_pay)

router = APIRouter(prefix="/api/job-changes", tags=["Job changes"])
staff = require("hr", "manager", "employee", "finance", "payroll_manager", module="hrms")


class SalaryInput(Input):
    structure_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    pay_basis: Literal["gross", "ctc", "basic"] | None = None
    pay_amount: Decimal | None = Field(default=None, gt=0, le=999999999, max_digits=12, decimal_places=2)


class ChangeInput(Input):
    employee_id: str = Field(min_length=1, max_length=100)
    change_type: Literal["promotion", "transfer", "role_change", "manager_change", "salary_revision"]
    effective_date: date
    departmentId: str | None = Field(default=None, max_length=100)
    jobTitleId: str | None = Field(default=None, max_length=100)
    branchId: str | None = Field(default=None, max_length=100)
    workLocation: str | None = Field(default=None, max_length=512)
    reportsToEmployeeId: str | None = Field(default=None, max_length=100)
    employmentType: str | None = Field(default=None, max_length=255)
    salary: SalaryInput | None = None
    reason: str = Field(min_length=5, max_length=2000)

    @model_validator(mode="after")
    def something_changes(self):
        if not any(field in self.model_fields_set for field in JOB_FIELDS) and not (self.salary and self.salary.model_dump(exclude_none=True)):
            raise ValueError("Choose at least one thing that changes")
        if self.change_type == "salary_revision" and not (self.salary and self.salary.model_dump(exclude_none=True)):
            raise ValueError("A salary revision needs the new salary")
        return self


class Decision(Input):
    note: str = Field(default="", max_length=2000)


def team_ids(db, user):
    own = linked_employee(db, user, required=False)
    if not own:
        return own, set()
    employees = table(db, "Employee")
    return own, set(db.scalars(select(employees.c.id).where(employees.c.reportsToEmployeeId == own["id"])))


def change_view(db, user, change, names):
    data = view(change)
    data["employee"] = names.get(change.employee_id)
    data["type_label"] = TYPE_LABELS[change.change_type]
    data["changes_named"] = labels(db, change.changes or {})
    data["previous_named"] = labels(db, change.previous or {})
    own = linked_employee(db, user, required=False)
    if not (sees_pay(user) or (own and own["id"] == change.employee_id and change.status == "applied")):
        data["salary"] = {"changed": True} if change.salary else None
        data["previous_salary"] = None
    return data


def employee_names(db, ids):
    employees = table(db, "Employee")
    rows = db.execute(select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode)
                      .where(employees.c.id.in_(list(ids)))).all() if ids else []
    return {row[0]: {"id": row[0], "name": f"{row[1]} {row[2]}".strip(), "employeeCode": row[3]} for row in rows}


def visible(db, user, change):
    if has_role(user, "hr", "admin") or (change.salary and sees_pay(user)):
        return True
    own, team = team_ids(db, user)
    return change.employee_id in team or change.requested_by == user.id or bool(own and own["id"] == change.employee_id and change.status == "applied")


@router.get("")
def list_changes(status: str = Query("", max_length=20), employee_id: str = Query("", max_length=100), user=Depends(staff), db=Depends(get_db)):
    apply_due(db, user)
    query = select(JobChange).where(JobChange.customer_id == user.customer_id)
    if status:
        query = query.where(JobChange.status == status)
    if employee_id:
        query = query.where(JobChange.employee_id == employee_id)
    changes = [change for change in db.scalars(query.order_by(JobChange.created_at.desc()).limit(500)) if visible(db, user, change)]
    names = employee_names(db, {change.employee_id for change in changes})
    return [change_view(db, user, change, names) for change in changes]


@router.get("/mine")
def my_changes(user=Depends(staff), db=Depends(get_db)):
    """The signed-in employee's applied changes (their career history), including their own salary revisions."""
    own = linked_employee(db, user, required=False)
    if not own:
        return []
    apply_due(db, user)
    changes = db.scalars(select(JobChange).where(JobChange.customer_id == user.customer_id, JobChange.employee_id == own["id"],
                                                 JobChange.status == "applied").order_by(JobChange.effective_date.desc())).all()
    names = employee_names(db, {own["id"]})
    return [change_view(db, user, change, names) for change in changes]


@router.get("/form-options")
def form_options(user=Depends(staff), db=Depends(get_db)):
    """Who this user may raise changes for, and the organization values a change can point to."""
    employees = table(db, "Employee")
    active = [{"id": row[0], "firstName": row[1], "lastName": row[2], "employeeCode": row[3]}
              for row in db.execute(select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode)
                                    .where(employees.c.status != "TERMINATED").order_by(employees.c.firstName))]
    own, team = team_ids(db, user)
    everyone = has_role(user, "hr", "admin") or sees_pay(user)
    people = [row for row in active if (everyone or row["id"] in team) and not (own and row["id"] == own["id"])]

    def named(model, field="name"):
        tbl = table(db, model)
        try:
            with db.begin_nested():
                return [{"id": row[0], "name": row[1]} for row in db.execute(select(tbl.c.id, tbl.c[field]).order_by(tbl.c[field]))]
        except Exception:
            return []
    person = lambda row: {"id": row["id"], "name": f"{row['firstName']} {row['lastName']}".strip(), "employeeCode": row["employeeCode"]}
    return {"people": [person(row) for row in people], "managers": [person(row) for row in active],
            "departments": named("Department"), "jobTitles": named("JobTitle"), "branches": named("Branch"),
            "canSeePay": sees_pay(user), "canDecide": has_role(user, "hr", "admin") or sees_pay(user)}


@router.get("/current/{employee_id}")
def current(employee_id: str, user=Depends(staff), db=Depends(get_db)):
    """Current job values (and salary for pay viewers) to prefill a change form."""
    employee = find_imported(db, "Employee", employee_id)
    own, team = team_ids(db, user)
    if not (has_role(user, "hr", "admin") or sees_pay(user) or employee_id in team):
        raise HTTPException(403, "You can only raise changes for your own team")
    job = current_job(employee)
    return {"job": job, "named": labels(db, job), "salary": current_salary(db, user.customer_id, employee_id) if sees_pay(user) else None,
            "hireDate": employee["hireDate"].isoformat()[:10] if employee["hireDate"] else None, "status": employee["status"]}


@router.post("", status_code=201)
def create(body: ChangeInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    employee = find_imported(db, "Employee", body.employee_id)
    if employee["status"] == "TERMINATED":
        raise HTTPException(409, "This employee has left")
    own, team = team_ids(db, user)
    if own and own["id"] == body.employee_id:
        raise HTTPException(403, "Someone else must raise a change to your own job")
    salary = body.salary.model_dump(mode="json", exclude_none=True) if body.salary else None
    if salary and not sees_pay(user):
        raise HTTPException(403, "Only Finance, Payroll Managers or administrators can change salary")
    from app.modules.approvals.service import rules
    if not has_role(user, "hr", "admin") and not sees_pay(user) and not rules(db, user.customer_id).job_changes.managers_can_raise:
        raise HTTPException(403, "In this company HR raises job changes")
    if not (has_role(user, "hr", "admin") or body.employee_id in team or (salary and sees_pay(user) and body.change_type == "salary_revision")):
        raise HTTPException(403, "You can only raise changes for your own team")
    if salary and not has_role(user, "hr", "admin") and body.change_type != "salary_revision" and body.employee_id not in team:
        raise HTTPException(403, "Finance raises salary revisions only")
    present = current_job(employee)
    changes = {field: (getattr(body, field) or None) for field in JOB_FIELDS if field in body.model_fields_set}
    changes = {field: value for field, value in changes.items() if value != present[field]}
    if not changes and not salary:
        raise HTTPException(422, "Nothing differs from the employee's current job")
    hired = employee["hireDate"].date() if isinstance(employee["hireDate"], datetime) else employee["hireDate"]
    if hired and body.effective_date < hired:
        raise HTTPException(422, "The change cannot take effect before the joining date")
    check_references(db, body.employee_id, changes)
    if db.scalar(select(JobChange.id).where(JobChange.customer_id == user.customer_id, JobChange.employee_id == body.employee_id,
                                            JobChange.status.in_(("pending", "approved")))):
        raise HTTPException(409, "This employee already has a change waiting; finish or cancel it first")
    change = JobChange(customer_id=user.customer_id, employee_id=body.employee_id, change_type=body.change_type,
                       effective_date=body.effective_date, changes=changes, previous={field: present[field] for field in changes},
                       salary=salary, previous_salary=current_salary(db, user.customer_id, body.employee_id) if salary else None,
                       reason=body.reason, status="pending", requested_by=user.id)
    db.add(change)
    audit(db, user, "job_change.requested", change, request, employee_id=body.employee_id, change_type=body.change_type,
          fields=sorted(changes), salary_changed=bool(salary))
    from app.core.notifications import notify_reviewers
    notify_reviewers(db, user, f"{TYPE_LABELS[body.change_type]} requested for {employee['firstName']} {employee['lastName']}.",
                     "/HRMS/Admin/EmployeeManagement/job-changes")
    return change_view(db, user, change, employee_names(db, {body.employee_id}))


def decidable(db, user, change_id):
    change = find(db, JobChange, change_id, user.customer_id, lock=True)
    if change.status != "pending":
        raise HTTPException(409, "Only pending changes can be decided")
    own = linked_employee(db, user, required=False)
    if own and own["id"] == change.employee_id:
        raise HTTPException(403, "Someone else must decide a change to your own job")
    if not has_role(user, "hr", "admin"):
        if not (change.salary and sees_pay(user) and change.change_type == "salary_revision" and not change.changes):
            raise HTTPException(403, "HR or an administrator decides job changes")
    if change.salary and not sees_pay(user):
        raise HTTPException(403, "This change includes salary, so Finance, a Payroll Manager or an administrator decides it")
    return change


@router.post("/{change_id}/approve")
def approve(change_id: str, body: Decision, request: Request, user=Depends(staff), db=Depends(get_db)):
    change = decidable(db, user, change_id)
    own_request = change.requested_by == user.id
    if own_request and not has_role(user, "admin"):
        raise HTTPException(403, "You raised this change, so someone else must approve it")
    change.status, change.decided_by, change.decided_at = "approved", user.id, utcnow()
    change.decision_note, change.self_approved = body.note.strip() or None, own_request
    audit(db, user, "job_change.approved", change, request, self_approved=own_request)
    if change.effective_date <= company_today(db):
        apply_change(db, user, change)
        audit(db, user, "job_change.applied", change, request)
    return change_view(db, user, change, employee_names(db, {change.employee_id}))


@router.post("/{change_id}/reject")
def reject(change_id: str, body: Decision, request: Request, user=Depends(staff), db=Depends(get_db)):
    change = decidable(db, user, change_id)
    if len(body.note.strip()) < 3:
        raise HTTPException(422, "Give a reason for rejecting the change")
    change.status, change.decided_by, change.decided_at, change.decision_note = "rejected", user.id, utcnow(), body.note.strip()
    audit(db, user, "job_change.rejected", change, request)
    return change_view(db, user, change, employee_names(db, {change.employee_id}))


@router.post("/{change_id}/cancel")
def cancel(change_id: str, body: Decision, request: Request, user=Depends(staff), db=Depends(get_db)):
    change = find(db, JobChange, change_id, user.customer_id, lock=True)
    if change.status not in ("pending", "approved"):
        raise HTTPException(409, "Only changes that have not taken effect can be cancelled")
    if change.requested_by != user.id and not has_role(user, "hr", "admin"):
        raise HTTPException(403, "Only the requester or HR can cancel this change")
    change.status, change.decision_note = "cancelled", body.note.strip() or None
    audit(db, user, "job_change.cancelled", change, request)
    return change_view(db, user, change, employee_names(db, {change.employee_id}))


@router.get("/{change_id}/letter")
def letter(change_id: str, request: Request, user=Depends(staff), db=Depends(get_db)):
    """Promotion, transfer or revision letter for an applied change, for HR or the employee."""
    change = find(db, JobChange, change_id, user.customer_id)
    own = linked_employee(db, user, required=False)
    owner = bool(own and own["id"] == change.employee_id)
    if not (owner or has_role(user, "hr", "admin")) or change.status != "applied":
        raise HTTPException(404, "Letter not available")
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    from app.modules.offboarding.router import company, long_date
    employee = find_imported(db, "Employee", change.employee_id)
    org, person = company(db), f"{employee['firstName']} {employee['lastName']}".strip()
    named = labels(db, change.changes or {})
    lines = [f"{field_label(field)}: <b>{named[field] or 'none'}</b>" for field in change.changes or {}]
    if change.salary and (owner or sees_pay(user)) and change.salary.get("pay_amount"):
        basis = {"gross": "monthly gross", "ctc": "annual CTC", "basic": "monthly basic"}.get(change.salary.get("pay_basis") or "gross", "monthly gross")
        lines.append(f"Revised {basis}: <b>INR {Decimal(change.salary['pay_amount']):,.2f}</b>")
    elif change.salary:
        lines.append("Your revised salary details are shared with you separately.")
    title = {"promotion": "Promotion Letter", "transfer": "Transfer Letter", "salary_revision": "Salary Revision Letter"}.get(change.change_type, "Change of Role Letter")
    opening = {"promotion": "We are pleased to inform you that you have been promoted.",
               "transfer": "This is to inform you that you are being transferred as below.",
               "salary_revision": "We are pleased to inform you that your salary has been revised."}.get(change.change_type, "This is to confirm the following change to your role.")
    styles = getSampleStyleSheet()
    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=25 * mm, rightMargin=25 * mm, topMargin=30 * mm, title=title, author=org)
    document.build([Paragraph(org, styles["Title"]), Spacer(1, 6 * mm), Paragraph(f"Date: {long_date(utcnow())}", styles["Normal"]),
                    Spacer(1, 8 * mm), Paragraph(f"Dear {person} (Employee ID {employee['employeeCode']}),", styles["Normal"]),
                    Spacer(1, 4 * mm), Paragraph(f"<b>{title}</b>", styles["Heading2"]), Paragraph(opening, styles["Normal"]),
                    Spacer(1, 3 * mm), *[Paragraph(line, styles["Normal"]) for line in lines], Spacer(1, 3 * mm),
                    Paragraph(f"This takes effect from <b>{long_date(change.effective_date)}</b>. All other terms of your employment remain unchanged.", styles["Normal"]),
                    Spacer(1, 16 * mm), Paragraph(f"For {org}", styles["Normal"]), Spacer(1, 14 * mm),
                    Paragraph("Authorised Signatory<br/>Human Resources", styles["Normal"])])
    audit(db, user, "job_change.letter_issued", change, request)
    return Response(buffer.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{change.change_type}-letter-{employee["employeeCode"]}.pdf"'})
