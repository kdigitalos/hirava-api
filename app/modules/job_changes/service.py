"""Applying approved job changes to the employee record, payroll profile and career history."""
from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import select

from app.core.access import has_role
from app.data.database import utcnow
from app.data.imported import find, table
from app.modules.job_changes.models import JobChange

JOB_FIELDS = ("departmentId", "jobTitleId", "branchId", "workLocation", "reportsToEmployeeId", "employmentType")
REFERENCES = {"departmentId": "Department", "jobTitleId": "JobTitle", "branchId": "Branch", "reportsToEmployeeId": "Employee"}
SALARY_FIELDS = ("structure_code", "pay_basis", "pay_amount")
TYPE_LABELS = {"promotion": "Promotion", "transfer": "Transfer", "role_change": "Role change",
               "manager_change": "Manager change", "salary_revision": "Salary revision"}


def sees_pay(user):
    return has_role(user, "finance", "payroll_manager", "admin")


def current_job(employee):
    return {field: employee[field] for field in JOB_FIELDS}


def current_salary(db, customer_id, employee_id):
    from app.modules.payroll.models import EmployeePayrollProfile
    profile = db.scalar(select(EmployeePayrollProfile).where(EmployeePayrollProfile.customer_id == customer_id,
                                                             EmployeePayrollProfile.employee_id == employee_id))
    if profile is None:
        return None
    return {"structure_code": profile.structure_code, "pay_basis": profile.pay_basis,
            "pay_amount": None if profile.pay_amount is None else format(profile.pay_amount, ".2f")}


def check_references(db, employee_id, changes):
    for field, model in REFERENCES.items():
        if changes.get(field):
            find(db, model, changes[field])
    manager = changes.get("reportsToEmployeeId")
    seen = {employee_id}
    while manager:
        if manager in seen:
            raise HTTPException(409, "This manager would create a reporting cycle")
        seen.add(manager)
        manager = find(db, "Employee", manager)["reportsToEmployeeId"]


def labels(db, values):
    """Readable names for referenced records, used in history, notifications and letters."""
    result = {}
    for field, value in values.items():
        if not value or field not in REFERENCES:
            result[field] = value
            continue
        record = find(db, REFERENCES[field], value, required=False) or {}
        result[field] = (f"{record.get('firstName', '')} {record.get('lastName', '')}".strip() if field == "reportsToEmployeeId"
                         else record.get("name") or record.get("title")) or value
    return result


def apply_change(db, actor, change):
    """Write the change to the employee and payroll profile, then record it in the career history."""
    from app.modules.workforce.imported_assets import insert
    from app.modules.workforce.imported_organization import update
    employee = find(db, "Employee", change.employee_id, lock=True)
    if employee["status"] == "TERMINATED":
        change.status, change.decision_note = "cancelled", "Employee left before the change took effect"
        return
    changes = dict(change.changes or {})
    check_references(db, change.employee_id, changes)
    change.previous = current_job(employee)
    if changes:
        values = dict(changes)
        details = dict(employee["employeeDetails"]) if isinstance(employee["employeeDetails"], dict) else {}
        if "workLocation" in values:
            details["location"] = values["workLocation"] or ""
        if "reportsToEmployeeId" in values:
            manager = find(db, "Employee", values["reportsToEmployeeId"]) if values["reportsToEmployeeId"] else None
            details["manager"] = f"{manager['firstName']} {manager['lastName']}".strip() if manager else ""
        if "workLocation" in values or "reportsToEmployeeId" in values:
            values["employeeDetails"] = details
        update(db, "Employee", change.employee_id, values)
    if change.salary:
        from decimal import Decimal
        from app.modules.payroll.models import EmployeePayrollProfile
        change.previous_salary = current_salary(db, change.customer_id, change.employee_id)
        profile = db.scalar(select(EmployeePayrollProfile).where(EmployeePayrollProfile.customer_id == change.customer_id,
                                                                 EmployeePayrollProfile.employee_id == change.employee_id).with_for_update())
        if profile is None:
            profile = EmployeePayrollProfile(customer_id=change.customer_id, employee_id=change.employee_id)
            db.add(profile)
        for field in SALARY_FIELDS:
            if change.salary.get(field) is not None:
                setattr(profile, field, Decimal(change.salary[field]) if field == "pay_amount" else change.salary[field])
        profile.updated_by, profile.updated_at = actor.id, utcnow()
    named = labels(db, changes)
    bullets = [f"{field_label(field)}: {named[field] or 'none'}" for field in changes]
    if change.salary:
        bullets.append("Salary revised")
    insert(db, "EmployeeLifecycleEvent", {"employeeId": change.employee_id, "kind": "OTHER", "title": TYPE_LABELS[change.change_type],
                                          "occurredOn": datetime.combine(change.effective_date, datetime.min.time()), "bullets": bullets[:12]})
    change.status, change.applied_at = "applied", utcnow()
    notify(db, actor, change, employee, f"Your {TYPE_LABELS[change.change_type].lower()} is effective from {change.effective_date:%d %b %Y}.")


def field_label(field):
    return {"departmentId": "Department", "jobTitleId": "Job title", "branchId": "Branch", "workLocation": "Work location",
            "reportsToEmployeeId": "Reports to", "employmentType": "Employment type"}[field]


def notify(db, actor, change, employee, message):
    from app.core.notifications import deliver
    from app.modules.offboarding.service import linked_account
    account = linked_account(db, employee, actor.customer_id)
    if account is not None and account.id != actor.id:
        deliver(db, actor, account.id, message, "/HRMS/Employee/my-profile")


def apply_due(db, actor, today=None):
    """Apply approved changes whose effective date has arrived. Safe to call repeatedly."""
    from app.core.business_time import company_today
    today = today or company_today(db)
    due = db.scalars(select(JobChange).where(JobChange.customer_id == actor.customer_id, JobChange.status == "approved",
                                             JobChange.effective_date <= today).order_by(JobChange.effective_date).with_for_update()).all()
    for change in due:
        apply_change(db, actor, change)
    return len(due)


def apply_scheduled(sessions, customer_id):
    """Scheduled run: apply due changes with a system actor (no signed-in user)."""
    from types import SimpleNamespace
    with sessions.begin() as db:
        return apply_due(db, SimpleNamespace(id=None, customer_id=customer_id))
