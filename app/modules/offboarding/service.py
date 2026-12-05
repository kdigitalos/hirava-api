"""Offboarding rules shared by the exit routes: who may act, held assets and completion effects."""
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.access import account_roles, has_role
from app.core.imported_identity import linked_employee
from app.core.models import User
from app.data.database import utcnow
from app.data.imported import find, has_table, table
from app.modules.offboarding.models import ClearanceOwner, ExitWorkflow


def exit_context(db, user, exit_id, lock=False):
    """Exit, employee and the viewer's relationship to it; 404 when the viewer has none."""
    record = find(db, "ExitRequest", exit_id, lock=lock)
    employee = find(db, "Employee", record["employeeId"])
    own = linked_employee(db, user, required=False)
    relation = {
        "hr": has_role(user, "hr", "admin"),
        "owner": bool(own and own["id"] == record["employeeId"]),
        "manager": bool(own and employee["reportsToEmployeeId"] == own["id"] and own["id"] != record["employeeId"]),
    }
    if not any(relation.values()) or (record["isDraft"] and not relation["owner"]):
        raise HTTPException(404, "Exit not found")
    return record, employee, relation


def workflow(db, customer_id, exit_id, create=False):
    row = db.scalar(select(ExitWorkflow).where(ExitWorkflow.customer_id == customer_id,
                                               ExitWorkflow.exit_request_id == exit_id).with_for_update())
    if row is None and create:
        row = ExitWorkflow(customer_id=customer_id, exit_request_id=exit_id)
        db.add(row)
        db.flush()
    return row


def assets_held(db, employee_id):
    assignments = table(db, "AssetAssignment")
    if not has_table(db, assignments):
        return 0
    return db.scalar(select(func.count()).select_from(assignments).where(
        assignments.c.employeeId == employee_id, assignments.c.returnedAt.is_(None))) or 0


def linked_account(db, employee, customer_id):
    """Native login linked to an employee through the retained directory bridge, if any."""
    if not employee["userId"]:
        return None
    bridge = find(db, "User", employee["userId"], required=False)
    subject = bridge and bridge["auth0Sub"]
    if not subject:
        return None
    condition = User.id == subject.removeprefix("local|") if subject.startswith("local|") else User.auth_subject == subject
    return db.scalar(select(User).where(User.customer_id == customer_id, condition).with_for_update())


def complete_exit(db, actor, record):
    """Close employment: mark the employee exited and revoke their login in the same transaction."""
    from app.modules.workforce.imported_organization import update
    employee = find(db, "Employee", record["employeeId"], lock=True)
    account = linked_account(db, employee, actor.customer_id)
    if account is not None and "admin" in account_roles(account):
        raise HTTPException(409, "Transfer administrator access before completing this exit")
    update(db, "Employee", employee["id"], {"status": "TERMINATED",
                                            "terminationDate": record["lastWorkingDate"] or employee["terminationDate"]})
    row = workflow(db, actor.customer_id, record["id"], create=True)
    if account is not None and account.active:
        account.active = False
        account.token_version += 1
        row.revoked_account_id = account.id
    row.access_revoked_at = utcnow()
    return row


CLEARANCE_DEPARTMENTS = ("IT", "Admin", "Finance", "HR")


def clearance_owners(db, customer_id):
    owners = {department: set() for department in CLEARANCE_DEPARTMENTS}
    for row in db.scalars(select(ClearanceOwner).where(ClearanceOwner.customer_id == customer_id)):
        owners.setdefault(row.department, set()).add(row.user_id)
    return owners


def can_sign(user, department, owners):
    """Named owners sign their department. Without owners, HR signs on the department's behalf
    (Finance may also sign its own department)."""
    if owners.get(department):
        return user.id in owners[department]
    if department == "Finance" and has_role(user, "finance"):
        return True
    return has_role(user, "hr", "admin")


def signs_on_behalf(user, department, owners):
    return department != "HR" and user.id not in owners.get(department, set())


def manager_of(db, employee):
    """The employee's reporting manager when they are still employed."""
    manager = find(db, "Employee", employee["reportsToEmployeeId"], required=False) if employee["reportsToEmployeeId"] else None
    return manager if manager and manager["status"] != "TERMINATED" else None


RESIGNATIONS = (None, "", "Resignation", "Voluntary Resignation")
TERMINATIONS = ("Probation Termination", "Termination")


def notify_exit_decision(db, actor, record, status):
    """Tell the employee that HR approved or rejected their exit (a rejected termination they were never told about stays silent)."""
    from app.core.notifications import deliver
    employee = find(db, "Employee", record["employeeId"])
    account = linked_account(db, employee, actor.customer_id)
    if account is None or account.id == actor.id:
        return
    last = record.get("lastWorkingDate")
    last_text = f"{last.day} {last:%b %Y}" if last else "the agreed date"
    if record.get("exitType") in TERMINATIONS:
        if status != "APPROVED":
            return
        message = f"Your employment ends on {last_text}. HR will share your letter and the exit steps with you."
    elif record.get("exitType") in RESIGNATIONS:
        message = (f"Your resignation was approved. Your last working day is {last_text}." if status == "APPROVED"
                   else "Your resignation was not approved. Please speak to HR.")
    else:
        message = (f"Your exit was approved. Your last working day is {last_text}." if status == "APPROVED"
                   else "Your exit request was not approved. Please speak to HR.")
    deliver(db, actor, account.id, message, "/HRMS/Employee/my-profile")


def notify_exit_filed(db, actor, record, by_hr):
    """Tell the employee (when HR filed for them) and their reporting manager that an exit was filed."""
    from app.core.notifications import deliver
    employee = find(db, "Employee", record["employeeId"])
    who = f"{employee['firstName']} {employee['lastName']}".strip()
    # A termination is told to the employee in person; the app notifies them once it is approved.
    if by_hr and record.get("exitType") not in TERMINATIONS:
        account = linked_account(db, employee, actor.customer_id)
        if account is not None and account.id != actor.id:
            deliver(db, actor, account.id, "HR has started an exit process for you. Open your profile to see the details.", "/HRMS/Employee/my-profile")
    manager = manager_of(db, employee)
    account = linked_account(db, manager, actor.customer_id) if manager else None
    if account is not None and account.id != actor.id:
        message = (f"HR has started an exit for {who}, who reports to you." if by_hr
                   else f"{who} has resigned. Please review and accept the resignation.")
        deliver(db, actor, account.id, message, "/HRMS/Employee/team-leave-approvals")
