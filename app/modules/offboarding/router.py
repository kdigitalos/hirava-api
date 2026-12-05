"""Offboarding steps around the retained exit request: manager acceptance, exit interview,
rehire eligibility and exit letters."""
import secrets
from datetime import date, datetime
from io import BytesIO
from typing import Literal

from fastapi import Depends, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import select

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.core.notifications import notify_reviewers
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, view
from app.data.database import get_db, utcnow
from app.data.imported import table
from app.modules.offboarding.models import ExitWorkflow
from app.modules.offboarding.service import RESIGNATIONS, TERMINATIONS, assets_held, exit_context, workflow
from app.modules.workforce.imported_leave import output
from app.modules.workforce.imported_organization import update

router = APIRouter(prefix="/api/offboarding", tags=["Offboarding"])
staff = require("hr", "employee", "manager", module="hrms")
hr = require("hr", module="hrms")
OPEN = ("PENDING", "PENDING_HR", "APPROVED", "IN_PROGRESS")


class ManagerAcceptance(Input):
    note: str = Field(min_length=3, max_length=2000)


class ExitInterview(Input):
    primary_reason: Literal["career_growth", "compensation", "manager", "work_life_balance", "relocation",
                            "higher_studies", "health_or_family", "role_or_work", "other"]
    rating_manager: int = Field(ge=1, le=5)
    rating_culture: int = Field(ge=1, le=5)
    rating_growth: int = Field(ge=1, le=5)
    would_recommend: bool
    would_return: bool
    feedback: str = Field(default="", max_length=5000)


class NoticeInput(Input):
    days: int = Field(ge=0, le=180)


class HandoverTask(Input):
    id: str = Field(default="", max_length=40)
    title: str = Field(min_length=2, max_length=300)
    done: bool = False


class HandoverInput(Input):
    tasks: list[HandoverTask] = Field(max_length=50)


DEFAULT_NOTICE_DAYS = 30


def notice(record, employee, row):
    """Required notice (exit override, else employee record, else company default), days served and shortfall."""
    details = employee["employeeDetails"] if isinstance(employee["employeeDetails"], dict) else {}
    stored = details.get("noticePeriodDays")
    required = row.notice_days if row and row.notice_days is not None else stored if isinstance(stored, int) and 0 <= stored <= 180 else DEFAULT_NOTICE_DAYS
    start, end = record["resignationDate"], record["lastWorkingDate"]
    served = (end - start).days if start and end else None
    shortfall = 0 if record["noticeWaived"] else max(0, required - served) if served is not None else None
    return {"required_days": required, "served_days": served, "shortfall_days": shortfall, "waived": bool(record["noticeWaived"])}


class Rehire(Input):
    eligible: bool
    note: str = Field(default="", max_length=2000)


def name(employee):
    return f"{employee['firstName']} {employee['lastName']}".strip()


def summary(db, user, record, employee, relation):
    row = workflow(db, user.customer_id, record["id"])
    data = view(row) if row else {"manager_status": "pending", "interview": None}
    if not relation["hr"]:
        # Rehire decisions and revocation details are HR records; the exit interview is shared only
        # with HR and the employee who wrote it.
        data = {key: value for key, value in data.items() if key not in ("rehire_eligible", "rehire_note", "revoked_account_id")}
        if not relation["owner"]:
            data.pop("interview", None)
    return output({
        "exit": {key: record[key] for key in ("id", "status", "exitType", "resignationDate", "lastWorkingDate", "noticeWaived", "reason")},
        "employee": {"id": employee["id"], "name": name(employee), "employeeCode": employee["employeeCode"]},
        "workflow": data,
        # The HR person who filed an exit for someone cannot approve it (administrators may, and it is recorded).
        "viewer": {**relation, "filed_it": bool(row and row.initiated_by_hr and row.initiated_by == user.id), "admin": has_role(user, "admin")},
        "assetsHeld": assets_held(db, employee["id"]) if relation["hr"] or relation["owner"] else None,
        "notice": notice(record, employee, row),
        "handover": (row.handover if row else None) or [],
        "lettersAvailable": relation["hr"] and record["status"] == "COMPLETED",
        "terminationLetterAvailable": relation["hr"] and record["exitType"] in TERMINATIONS and record["status"] in ("APPROVED", "IN_PROGRESS", "COMPLETED"),
        "hasManager": bool(employee["reportsToEmployeeId"]),
        "clearanceComplete": clearance_done(record) if relation["hr"] else None,
    })


def clearance_done(record):
    from app.modules.workforce.imported_exit_clearance import all_approved, clearance_state
    return all_approved(clearance_state(record["clearanceJson"]))


@router.get("/exits/{exit_id}")
def exit_detail(exit_id: str, user=Depends(staff), db=Depends(get_db)):
    record, employee, relation = exit_context(db, user, exit_id)
    return summary(db, user, record, employee, relation)


@router.get("/team-exits")
def team_exits(user=Depends(staff), db=Depends(get_db)):
    own = linked_employee(db, user, required=False)
    if not own:
        return []
    exits, employees = table(db, "ExitRequest"), table(db, "Employee")
    rows = db.execute(select(exits, employees.c.firstName, employees.c.lastName, employees.c.employeeCode)
                      .join(employees, employees.c.id == exits.c.employeeId)
                      .where(employees.c.reportsToEmployeeId == own["id"], employees.c.id != own["id"],
                             exits.c.isDraft.is_(False)).order_by(exits.c.createdAt.desc())).mappings().all()
    flows = {row.exit_request_id: row for row in db.scalars(select(ExitWorkflow).where(
        ExitWorkflow.customer_id == user.customer_id, ExitWorkflow.exit_request_id.in_([r[exits.c.id] for r in rows])))}
    return output([{
        "id": r[exits.c.id], "status": r[exits.c.status], "exitType": r[exits.c.exitType],
        "resignationDate": r[exits.c.resignationDate], "lastWorkingDate": r[exits.c.lastWorkingDate],
        "employee": {"name": f"{r['firstName']} {r['lastName']}".strip(), "employeeCode": r["employeeCode"]},
        "managerStatus": flows[r[exits.c.id]].manager_status if r[exits.c.id] in flows else "pending",
        "withdrawn": bool(r[exits.c.id] in flows and flows[r[exits.c.id]].withdrawn_at),
    } for r in rows])


@router.post("/exits/{exit_id}/manager-acceptance")
def accept_resignation(exit_id: str, body: ManagerAcceptance, request: Request, user=Depends(staff), db=Depends(get_db)):
    record, employee, relation = exit_context(db, user, exit_id, lock=True)
    if not relation["manager"]:
        raise HTTPException(403, "Only the employee's reporting manager can accept this resignation")
    if record["status"] != "PENDING":
        raise HTTPException(409, "This exit is no longer waiting for the manager")
    row = workflow(db, user.customer_id, exit_id, create=True)
    if record["exitType"] not in RESIGNATIONS or row.initiated_by_hr:
        raise HTTPException(409, "Only a resignation waits for the manager; HR decides this exit")
    row.manager_status, row.manager_note = "accepted", body.note
    row.manager_decided_by, row.manager_decided_at = user.id, utcnow()
    update(db, "ExitRequest", exit_id, {"status": "PENDING_HR"})
    audit(db, user, "exit.manager_accepted", row, request)
    notify_reviewers(db, user, f"{name(employee)}'s resignation was accepted by their manager and needs HR review.",
                     "/HRMS/Admin/ExitManagement/exit-employees")
    return summary(db, user, {**record, "status": "PENDING_HR"}, employee, relation)


class Withdrawal(Input):
    reason: str = Field(default="", max_length=2000)


@router.post("/exits/{exit_id}/withdraw")
def withdraw_resignation(exit_id: str, body: Withdrawal, request: Request, user=Depends(staff), db=Depends(get_db)):
    from app.modules.workforce.imported_exits import RESIGNATIONS
    record, employee, relation = exit_context(db, user, exit_id, lock=True)
    if not relation["owner"]:
        raise HTTPException(403, "Only the employee can withdraw their resignation")
    row = workflow(db, user.customer_id, exit_id, create=True)
    if record["exitType"] not in RESIGNATIONS or row.initiated_by_hr:
        raise HTTPException(409, "Only a resignation you filed yourself can be withdrawn; contact HR")
    if record["isDraft"] or record["status"] not in ("PENDING", "PENDING_HR"):
        raise HTTPException(409, "HR has already approved this resignation; contact HR to withdraw it")
    row.withdrawn_at, row.withdrawal_reason = utcnow(), body.reason.strip() or None
    update(db, "ExitRequest", exit_id, {"status": "REJECTED"})
    audit(db, user, "exit.withdrawn", row, request)
    message = f"{name(employee)} withdrew their resignation."
    notify_reviewers(db, user, message, "/HRMS/Admin/ExitManagement/exit-employees")
    from app.core.notifications import deliver
    from app.modules.offboarding.service import linked_account, manager_of
    manager = manager_of(db, employee)
    account = linked_account(db, manager, user.customer_id) if manager else None
    if account is not None and account.id != user.id:
        deliver(db, user, account.id, message, "/HRMS/Employee/team-leave-approvals")
    return summary(db, user, {**record, "status": "REJECTED"}, employee, relation)


@router.put("/exits/{exit_id}/interview")
def save_interview(exit_id: str, body: ExitInterview, request: Request, user=Depends(staff), db=Depends(get_db)):
    record, employee, relation = exit_context(db, user, exit_id, lock=True)
    if not relation["owner"]:
        raise HTTPException(403, "Only the departing employee can complete the exit interview")
    if record["status"] not in OPEN:
        raise HTTPException(409, "The exit interview is closed for this exit")
    row = workflow(db, user.customer_id, exit_id, create=True)
    row.interview, row.interview_submitted_at = body.model_dump(), utcnow()
    audit(db, user, "exit.interview_submitted", row, request)
    return summary(db, user, record, employee, relation)


@router.put("/exits/{exit_id}/rehire")
def set_rehire(exit_id: str, body: Rehire, request: Request, user=Depends(hr), db=Depends(get_db)):
    record, employee, relation = exit_context(db, user, exit_id, lock=True)
    if relation["owner"]:
        raise HTTPException(403, "Another HR administrator must record your rehire eligibility")
    row = workflow(db, user.customer_id, exit_id, create=True)
    row.rehire_eligible, row.rehire_note = body.eligible, body.note or None
    audit(db, user, "exit.rehire_recorded", row, request, eligible=body.eligible)
    return summary(db, user, record, employee, relation)


def company(db):
    profile = table(db, "OrganizationCompanyProfile")
    row = db.execute(select(profile).limit(1)).mappings().first()
    return row[profile.c.companyName] if row and row[profile.c.companyName] else "the Company"


def long_date(value):
    if isinstance(value, datetime):
        value = value.date()
    return value.strftime("%d %B %Y") if isinstance(value, date) else "-"


@router.get("/exits/{exit_id}/letters/{kind}")
def letter(exit_id: str, kind: Literal["experience", "relieving", "termination"], request: Request, user=Depends(hr), db=Depends(get_db)):
    record, employee, _ = exit_context(db, user, exit_id)
    if kind == "termination":
        if record["exitType"] not in TERMINATIONS:
            raise HTTPException(409, "A termination letter is only issued for a termination")
        if record["status"] not in ("APPROVED", "IN_PROGRESS", "COMPLETED"):
            raise HTTPException(409, "The termination letter is issued once the termination is approved")
    elif record["status"] != "COMPLETED":
        raise HTTPException(409, "Letters are issued after the exit is completed")
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    titles = {"experience": "Experience Certificate", "relieving": "Relieving Letter", "termination": "Termination of Employment"}
    designation = table(db, "JobTitle")
    role = db.scalar(select(designation.c.name).where(designation.c.id == employee["jobTitleId"])) if employee["jobTitleId"] else None
    org, person = company(db), name(employee)
    start, end = long_date(employee["hireDate"]), long_date(record["lastWorkingDate"] or employee["terminationDate"])
    styles = getSampleStyleSheet()
    body = {
        "experience": f"This is to certify that <b>{person}</b> (Employee ID {employee['employeeCode']}) was employed with "
                      f"{org}{' as ' + role if role else ''} from {start} to {end}. During this period we found their "
                      "conduct and performance satisfactory. We wish them every success in their future endeavours.",
        "relieving": f"This is to confirm that <b>{person}</b> (Employee ID {employee['employeeCode']}){', ' + role + ',' if role else ''} "
                     f"has been relieved from the services of {org} with effect from the close of business on {end}, "
                     "after completing the exit formalities. We thank them for their contributions.",
        "termination": (f"Further to the review of your performance during your probation period, we write to confirm that your employment "
                        f"with {org}{' as ' + role if role else ''}, which began on {start}, will end with effect from the close of business on "
                        f"{end}." if record["exitType"] == "Probation Termination" else
                        f"We write to confirm that your employment with {org}{' as ' + role if role else ''}, which began on {start}, "
                        f"will end with effect from the close of business on {end}.")
                       + (" Your notice period has been waived and will be settled in lieu." if record["noticeWaived"] else "")
                       + " Please return all company property and complete the exit formalities before this date. Your Full and Final "
                         "settlement, including any salary and leave due to you, will be processed after the exit formalities are complete.",
    }[kind]
    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=25 * mm, rightMargin=25 * mm, topMargin=30 * mm,
                                 title=titles[kind], author=org)
    document.build([Paragraph(org, styles["Title"]), Spacer(1, 6 * mm), Paragraph(f"Date: {long_date(utcnow())}", styles["Normal"]),
                    Spacer(1, 10 * mm), Paragraph(f"<b>{titles[kind]}</b>", styles["Heading2"]), Spacer(1, 4 * mm),
                    Paragraph(f"Dear {person}," if kind == "termination" else "To whom it may concern,", styles["Normal"]), Spacer(1, 4 * mm), Paragraph(body, styles["Normal"]),
                    Spacer(1, 18 * mm), Paragraph(f"For {org}", styles["Normal"]), Spacer(1, 14 * mm),
                    Paragraph("Authorised Signatory<br/>Human Resources", styles["Normal"])])
    row = workflow(db, user.customer_id, exit_id, create=True)
    audit(db, user, f"exit.{kind}_letter_issued", row, request)
    filename = f"{kind}-letter-{employee['employeeCode']}.pdf"
    return Response(buffer.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.put("/exits/{exit_id}/notice")
def set_notice(exit_id: str, body: NoticeInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    record, employee, relation = exit_context(db, user, exit_id, lock=True)
    if relation["owner"]:
        raise HTTPException(403, "Another HR administrator must set your notice period")
    row = workflow(db, user.customer_id, exit_id, create=True)
    row.notice_days = body.days
    audit(db, user, "exit.notice_set", row, request, days=body.days)
    return summary(db, user, record, employee, relation)


@router.put("/exits/{exit_id}/handover")
def save_handover(exit_id: str, body: HandoverInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    """HR and the manager plan the handover; the departing employee can only tick tasks off."""
    record, employee, relation = exit_context(db, user, exit_id, lock=True)
    if record["status"] not in OPEN:
        raise HTTPException(409, "The handover is closed for this exit")
    row = workflow(db, user.customer_id, exit_id, create=True)
    current = {task["id"]: task for task in (row.handover or [])}
    if relation["hr"] or relation["manager"]:
        tasks = [{"id": task.id if task.id in current else secrets.token_hex(6), "title": task.title, "done": task.done} for task in body.tasks]
    elif relation["owner"]:
        if [task.id for task in body.tasks] != list(current) or any(task.title != current[task.id]["title"] for task in body.tasks):
            raise HTTPException(403, "Only HR or your manager can change the handover tasks; you can mark them done")
        tasks = [{**current[task.id], "done": task.done} for task in body.tasks]
    else:
        raise HTTPException(403, "You cannot change this handover")
    row.handover = tasks
    audit(db, user, "exit.handover_updated", row, request, done=sum(task["done"] for task in tasks), total=len(tasks))
    return summary(db, user, record, employee, relation)


# ---- Clearance owners --------------------------------------------------------------------------------

class OwnersInput(Input):
    IT: list[str] = Field(default_factory=list, max_length=20)
    Admin: list[str] = Field(default_factory=list, max_length=20)
    Finance: list[str] = Field(default_factory=list, max_length=20)
    HR: list[str] = Field(default_factory=list, max_length=20)


def person(account):
    from app.core.access import account_roles
    return {"id": account.id, "name": account.name, "email": account.email, "roles": sorted(account_roles(account))}


@router.get("/clearance-owners")
def get_clearance_owners(user=Depends(hr), db=Depends(get_db)):
    from app.core.models import User
    from app.modules.offboarding.service import clearance_owners
    accounts = {account.id: account for account in db.scalars(select(User).where(
        User.customer_id == user.customer_id, User.active.is_(True), User.role != "candidate").order_by(User.name))}
    owners = clearance_owners(db, user.customer_id)
    return {"owners": {department: [person(accounts[i]) for i in ids if i in accounts] for department, ids in owners.items()},
            "people": [person(account) for account in accounts.values()],
            "canEdit": has_role(user, "admin")}


@router.put("/clearance-owners")
def set_clearance_owners(body: OwnersInput, request: Request, user=Depends(require(module="hrms")), db=Depends(get_db)):
    """Administrators name who signs each clearance department. Departments left empty are signed by HR on their behalf."""
    from app.core.models import User
    from app.modules.offboarding.models import ClearanceOwner
    wanted = body.model_dump()
    ids = {i for values in wanted.values() for i in values}
    found = set(db.scalars(select(User.id).where(User.customer_id == user.customer_id, User.active.is_(True),
                                                 User.role != "candidate", User.id.in_(ids))))
    if ids - found:
        raise HTTPException(422, "Choose active staff accounts as clearance owners")
    for row in db.scalars(select(ClearanceOwner).where(ClearanceOwner.customer_id == user.customer_id)):
        db.delete(row)
    db.flush()
    for department, values in wanted.items():
        for account_id in dict.fromkeys(values):
            db.add(ClearanceOwner(customer_id=user.customer_id, department=department, user_id=account_id))
    db.flush()
    audit(db, user, "exit.clearance_owners_set", user, request, owners=wanted)
    return get_clearance_owners(user, db)


@router.get("/my-clearances")
def my_clearances(user=Depends(require("hr", "finance", "clearance", module="hrms")), db=Depends(get_db)):
    """Exits waiting for a department this person signs."""
    from app.modules.workforce.imported_assets import rows as imported_rows
    from app.modules.offboarding.service import can_sign, clearance_owners
    from app.modules.workforce.imported_exit_clearance import clearance_state
    owners = clearance_owners(db, user.customer_id)
    signable = {department for department in owners if can_sign(user, department, owners)}
    own = linked_employee(db, user, required=False)
    exits = table(db, "ExitRequest")
    employees = table(db, "Employee")
    result = []
    for record in imported_rows(db, "ExitRequest", exits.c.status.in_(("APPROVED", "IN_PROGRESS")), order=exits.c.lastWorkingDate):
        if own and record["employeeId"] == own["id"]:
            continue
        pending = [department for department in clearance_state(record["clearanceJson"])["departments"]
                   if department["key"] in signable and department["status"] == "Pending"]
        if not pending:
            continue
        employee = db.execute(select(employees.c.firstName, employees.c.lastName, employees.c.employeeCode)
                              .where(employees.c.id == record["employeeId"])).first()
        result.append({"exitId": record["id"], "employee": {"name": f"{employee[0]} {employee[1]}".strip(), "employeeCode": employee[2]},
                       "lastWorkingDate": record["lastWorkingDate"], "departments": pending})
    return output(result)
