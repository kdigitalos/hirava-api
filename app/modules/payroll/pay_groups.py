"""Pay groups: one salary structure serves many pay groups, and each employee belongs to at most one pay group at a time.

Memberships are effective-dated and only ever end-dated, so salary history is never lost. The employee's payroll
profile (structure code and payroll group) follows their current membership; their own amount (CTC) is kept, so the
same structure gives each employee their own breakdown."""
from datetime import date, timedelta
from typing import Literal

from fastapi import Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from app.core.business_time import company_today
from app.core.compatibility_routing import APIRouter
from app.core.schemas import Input
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from .engine import CalculationError, calculate
from .masters import managers, readers, stored_profile
from .models import EmployeePayrollProfile, PayGroup, PayGroupAssignment, SalaryStructure

router = APIRouter(prefix="/api/payroll", tags=["Payroll pay groups"])
Code = Field(pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
Reason = Field(min_length=3, max_length=1000)


class GroupInput(Input):
    code: str = Code
    name: str = Field(min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=1000)
    structure_code: str = Code
    frequency: Literal["monthly", "semi_monthly", "weekly"] = "monthly"
    pay_day: int = Field(default=1, ge=1, le=31)
    reason: str = Reason


class GroupPatch(Input):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=1000)
    structure_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    frequency: Literal["monthly", "semi_monthly", "weekly"] | None = None
    pay_day: int | None = Field(default=None, ge=1, le=31)
    status: Literal["active", "inactive"] | None = None
    reason: str = Reason
    expected_version: int = Field(ge=1)


class AssignInput(Input):
    employee_ids: list[str] = Field(min_length=1, max_length=500)
    start_date: date
    reason: str = Reason


class RemoveInput(Input):
    end_date: date
    reason: str = Reason


class TransferInput(Input):
    to_pay_group_id: str = Field(min_length=1, max_length=36)
    effective_date: date
    reason: str = Reason


# ---- Lookups -------------------------------------------------------------------------------------------

def structure_in_force(db, customer_id, code, on):
    return db.scalar(select(SalaryStructure).where(SalaryStructure.customer_id == customer_id, SalaryStructure.code == code,
                                                   SalaryStructure.effective_from <= on).order_by(SalaryStructure.effective_from.desc()).limit(1))


def structure_names(db, customer_id):
    """Latest name of every structure code."""
    names = {}
    for row in db.scalars(select(SalaryStructure).where(SalaryStructure.customer_id == customer_id).order_by(SalaryStructure.effective_from)):
        names[row.code] = row.name
    return names


def employees_by_id(db, ids=None):
    from app.data.imported import table
    employees = table(db, "Employee")
    query = select(employees.c.id, employees.c.employeeCode, employees.c.firstName, employees.c.lastName, employees.c.status, employees.c.employmentType)
    if ids is not None:
        query = query.where(employees.c.id.in_(list(ids)))
    return {row[0]: {"employee_id": row[0], "code": row[1], "name": f"{row[2]} {row[3]}".strip(), "status": row[4], "employment_type": row[5]}
            for row in db.execute(query).all()}


def group_or_404(db, customer_id, group_id, lock=False):
    return find(db, PayGroup, group_id, customer_id, lock=lock)


def memberships(db, customer_id, employee_id):
    return db.scalars(select(PayGroupAssignment).where(PayGroupAssignment.customer_id == customer_id, PayGroupAssignment.employee_id == employee_id)
                      .order_by(PayGroupAssignment.start_date)).all()


def overlapping(db, customer_id, employee_id, from_date):
    """Memberships still running on or after from_date (open, or ending on/after it)."""
    return db.scalars(select(PayGroupAssignment).where(PayGroupAssignment.customer_id == customer_id, PayGroupAssignment.employee_id == employee_id,
        or_(PayGroupAssignment.end_date.is_(None), PayGroupAssignment.end_date >= from_date))).all()


def open_membership(db, customer_id, group_id, employee_id, lock=False):
    query = select(PayGroupAssignment).where(PayGroupAssignment.customer_id == customer_id, PayGroupAssignment.pay_group_id == group_id,
        PayGroupAssignment.employee_id == employee_id, PayGroupAssignment.end_date.is_(None))
    found = db.scalar(query.with_for_update() if lock else query)
    if found is None:
        raise HTTPException(404, "This employee is not in this pay group")
    return found


def ctc_of(profile):
    if profile is None or profile.pay_amount is None:
        return None
    return {"amount": format(profile.pay_amount, ".2f"), "basis": profile.pay_basis}


def membership_view(row, people, profiles, today):
    person = people.get(row.employee_id, {"employee_id": row.employee_id, "code": "?", "name": "Unknown employee", "status": None})
    state = "scheduled" if row.start_date > today else "ended" if row.end_date and row.end_date < today else "current"
    return {"id": row.id, **person, "start_date": row.start_date, "end_date": row.end_date, "state": state,
            "start_kind": row.start_kind, "end_kind": row.end_kind, "start_reason": row.start_reason, "end_reason": row.end_reason,
            "ctc": ctc_of(profiles.get(row.employee_id))}


def profiles_for(db, customer_id, employee_ids):
    ids = list(employee_ids)
    if not ids:
        return {}
    return {profile.employee_id: profile for profile in db.scalars(select(EmployeePayrollProfile).where(
        EmployeePayrollProfile.customer_id == customer_id, EmployeePayrollProfile.employee_id.in_(ids)))}


# ---- Keep payroll profiles in step with memberships ----------------------------------------------------

def sync_profiles(db, customer_id, today=None):
    """Point each employee's payroll profile at their current pay group's structure; clear it when they have none."""
    today = today or company_today(db)
    groups = {group.id: group for group in db.scalars(select(PayGroup).where(PayGroup.customer_id == customer_id))}
    if not groups:
        return
    current = {row.employee_id: groups[row.pay_group_id] for row in db.scalars(select(PayGroupAssignment).where(
        PayGroupAssignment.customer_id == customer_id, PayGroupAssignment.start_date <= today,
        or_(PayGroupAssignment.end_date.is_(None), PayGroupAssignment.end_date >= today)))}
    codes = {group.code for group in groups.values()}
    profiles = db.scalars(select(EmployeePayrollProfile).where(EmployeePayrollProfile.customer_id == customer_id, or_(
        EmployeePayrollProfile.employee_id.in_(list(current)), EmployeePayrollProfile.payroll_group.in_(list(codes))))).all()
    for profile in profiles:
        group = current.get(profile.employee_id)
        wanted = (group.structure_code, group.code) if group else (None, None)
        if (profile.structure_code, profile.payroll_group) != wanted and (group or profile.payroll_group in codes):
            profile.structure_code, profile.payroll_group = wanted
            profile.updated_at = utcnow()
    db.flush()


def managed_group(db, customer_id, employee_id):
    """The pay group currently or next in charge of this employee's structure, if any."""
    rows = overlapping(db, customer_id, employee_id, company_today(db))
    return db.get(PayGroup, rows[0].pay_group_id) if rows else None


# ---- Pay groups ----------------------------------------------------------------------------------------

def group_view(db, group, names, today):
    rows = db.scalars(select(PayGroupAssignment).where(PayGroupAssignment.customer_id == group.customer_id, PayGroupAssignment.pay_group_id == group.id,
        or_(PayGroupAssignment.end_date.is_(None), PayGroupAssignment.end_date >= today))).all()
    return {**view(group), "structure_name": names.get(group.structure_code),
            "structure_in_force": structure_in_force(db, group.customer_id, group.structure_code, today) is not None,
            "employee_count": sum(1 for row in rows if row.start_date <= today), "scheduled_count": sum(1 for row in rows if row.start_date > today)}


@router.get("/pay-groups")
def pay_groups(user=Depends(readers), db=Depends(get_db)):
    today = company_today(db)
    sync_profiles(db, user.customer_id, today)
    names = structure_names(db, user.customer_id)
    return [group_view(db, group, names, today) for group in db.scalars(select(PayGroup).where(PayGroup.customer_id == user.customer_id).order_by(PayGroup.code))]


@router.post("/pay-groups", status_code=201)
def create_pay_group(body: GroupInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    if body.structure_code not in structure_names(db, user.customer_id):
        raise HTTPException(422, f"Salary structure {body.structure_code} does not exist")
    group = PayGroup(customer_id=user.customer_id, created_by=user.id, status="active",
                     **body.model_dump(exclude={"reason"}))
    db.add(group)
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, f"A pay group with code {body.code} already exists") from exc
    audit(db, user, "payroll.pay_group.created", group, request, reason=body.reason, structure_code=body.structure_code)
    return group_view(db, group, structure_names(db, user.customer_id), company_today(db))


@router.patch("/pay-groups/{group_id}")
def update_pay_group(group_id: str, body: GroupPatch, request: Request, user=Depends(managers), db=Depends(get_db)):
    group = group_or_404(db, user.customer_id, group_id, lock=True)
    if body.expected_version != group.version:
        raise HTTPException(409, "Pay group changed; reload before saving")
    today = company_today(db)
    values = body.model_dump(exclude={"reason", "expected_version"}, exclude_unset=True)
    if values.get("structure_code") and values["structure_code"] not in structure_names(db, user.customer_id):
        raise HTTPException(422, f"Salary structure {values['structure_code']} does not exist")
    if values.get("status") == "inactive" and group.status != "inactive":
        members = db.scalars(select(PayGroupAssignment.id).where(PayGroupAssignment.customer_id == user.customer_id, PayGroupAssignment.pay_group_id == group.id,
            or_(PayGroupAssignment.end_date.is_(None), PayGroupAssignment.end_date >= today))).all()
        if members:
            raise HTTPException(409, f"Move or remove the {len(members)} employee(s) in this pay group before deactivating it")
    changes = {key: {"old": getattr(group, key), "new": value} for key, value in values.items() if getattr(group, key) != value}
    for key, value in values.items():
        setattr(group, key, value)
    db.flush()
    audit(db, user, "payroll.pay_group.updated", group, request, reason=body.reason, changes={k: {a: str(b) if b is not None else None for a, b in v.items()} for k, v in changes.items()})
    if "structure_code" in changes:
        sync_profiles(db, user.customer_id, today)
    return group_view(db, group, structure_names(db, user.customer_id), today)


@router.get("/pay-groups/{group_id}")
def pay_group(group_id: str, user=Depends(readers), db=Depends(get_db)):
    group = group_or_404(db, user.customer_id, group_id)
    today = company_today(db)
    sync_profiles(db, user.customer_id, today)
    rows = db.scalars(select(PayGroupAssignment).where(PayGroupAssignment.customer_id == user.customer_id, PayGroupAssignment.pay_group_id == group.id)
                      .order_by(PayGroupAssignment.start_date.desc())).all()
    ids = {row.employee_id for row in rows}
    people, profiles = employees_by_id(db, ids), profiles_for(db, user.customer_id, ids)
    members = [membership_view(row, people, profiles, today) for row in rows]
    return {"group": group_view(db, group, structure_names(db, user.customer_id), today),
            "members": [item for item in members if item["state"] != "ended"], "history": [item for item in members if item["state"] == "ended"]}


@router.get("/pay-groups/{group_id}/candidates")
def candidates(group_id: str, user=Depends(readers), db=Depends(get_db)):
    """Employees who could be added here, and why some cannot (already in a group, no CTC, left)."""
    group = group_or_404(db, user.customer_id, group_id)
    today = company_today(db)
    people = {key: value for key, value in employees_by_id(db).items() if value["status"] != "TERMINATED"}
    profiles = profiles_for(db, user.customer_id, people)
    groups = {item.id: item for item in db.scalars(select(PayGroup).where(PayGroup.customer_id == user.customer_id))}
    running = {}
    for row in db.scalars(select(PayGroupAssignment).where(PayGroupAssignment.customer_id == user.customer_id,
                                                           or_(PayGroupAssignment.end_date.is_(None), PayGroupAssignment.end_date >= today))):
        running.setdefault(row.employee_id, row)
    result = []
    for employee_id, person in sorted(people.items(), key=lambda item: item[1]["name"].casefold()):
        membership = running.get(employee_id)
        if membership and membership.pay_group_id == group.id:
            continue
        current = groups.get(membership.pay_group_id) if membership else None
        ctc = ctc_of(profiles.get(employee_id))
        blocked = (f"Already in {current.name} — use Transfer" if current else "Enter CTC first" if ctc is None else None)
        result.append({**person, "ctc": ctc, "current_group": {"id": current.id, "name": current.name} if current else None, "blocked": blocked})
    return result


# ---- Memberships ---------------------------------------------------------------------------------------

def check_target(db, customer_id, group, on):
    if group.status != "active":
        raise HTTPException(409, f"{group.name} is inactive")
    if structure_in_force(db, customer_id, group.structure_code, on) is None:
        raise HTTPException(409, f"Salary structure {group.structure_code} has no version in force on {on.isoformat()}")


def employee_problem(db, customer_id, employee_id, people, start):
    person = people.get(employee_id)
    if person is None:
        return "Employee not found"
    if person["status"] == "TERMINATED":
        return "Employee has left"
    if ctc_of(stored_profile(db, customer_id, employee_id)) is None:
        return "Enter CTC first"
    running = overlapping(db, customer_id, employee_id, start)
    if running:
        other = db.get(PayGroup, running[0].pay_group_id)
        return f"Already in {other.name if other else 'another pay group'} — use Transfer"
    return None


@router.post("/pay-groups/{group_id}/members")
def add_members(group_id: str, body: AssignInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    """Bulk add: valid employees are assigned and the rest are reported with the reason, so one problem does not block the others."""
    group = group_or_404(db, user.customer_id, group_id, lock=True)
    check_target(db, user.customer_id, group, body.start_date)
    ids = list(dict.fromkeys(body.employee_ids))
    people = employees_by_id(db, ids)
    assigned, failed = [], []
    for employee_id in ids:
        problem = employee_problem(db, user.customer_id, employee_id, people, body.start_date)
        if problem:
            failed.append({"employee_id": employee_id, "name": people.get(employee_id, {}).get("name", employee_id), "reason": problem})
            continue
        row = PayGroupAssignment(customer_id=user.customer_id, pay_group_id=group.id, employee_id=employee_id, start_date=body.start_date,
                                 start_reason=body.reason, start_kind="assigned", created_by=user.id)
        db.add(row)
        db.flush()
        audit(db, user, "payroll.pay_group.member_added", row, request, pay_group=group.code, employee_id=employee_id,
              start_date=body.start_date.isoformat(), reason=body.reason)
        assigned.append({"employee_id": employee_id, "name": people[employee_id]["name"]})
    sync_profiles(db, user.customer_id)
    return {"assigned": assigned, "failed": failed}


@router.post("/pay-groups/{group_id}/members/{employee_id}/remove")
def remove_member(group_id: str, employee_id: str, body: RemoveInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    """End the membership on end_date (their last day in the group). The employee and their salary history stay."""
    group = group_or_404(db, user.customer_id, group_id)
    row = open_membership(db, user.customer_id, group.id, employee_id, lock=True)
    if body.end_date < row.start_date:
        raise HTTPException(422, f"The last day must be on or after the joining date in this group ({row.start_date.isoformat()})")
    row.end_date, row.end_reason, row.end_kind, row.ended_by, row.ended_at = body.end_date, body.reason, "removed", user.id, utcnow()
    db.flush()
    audit(db, user, "payroll.pay_group.member_removed", row, request, pay_group=group.code, employee_id=employee_id,
          end_date=body.end_date.isoformat(), reason=body.reason)
    sync_profiles(db, user.customer_id)
    return {"removed": employee_id, "end_date": body.end_date, "unassigned_from": body.end_date + timedelta(days=1)}


@router.post("/pay-groups/{group_id}/members/{employee_id}/transfer")
def transfer_member(group_id: str, employee_id: str, body: TransferInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    """Move to another pay group from effective_date: the old membership ends the day before and the new one starts that day."""
    group = group_or_404(db, user.customer_id, group_id)
    target = group_or_404(db, user.customer_id, body.to_pay_group_id, lock=True)
    if target.id == group.id:
        raise HTTPException(422, "Choose a different pay group")
    row = open_membership(db, user.customer_id, group.id, employee_id, lock=True)
    if body.effective_date <= row.start_date:
        raise HTTPException(422, f"The transfer date must be after the joining date in this group ({row.start_date.isoformat()})")
    check_target(db, user.customer_id, target, body.effective_date)
    if ctc_of(stored_profile(db, user.customer_id, employee_id)) is None:
        raise HTTPException(422, "Enter CTC first")
    if any(other.id != row.id for other in overlapping(db, user.customer_id, employee_id, body.effective_date)):
        raise HTTPException(409, "This employee already has another pay group change on or after that date")
    row.end_date, row.end_reason, row.end_kind, row.ended_by, row.ended_at = body.effective_date - timedelta(days=1), body.reason, "transferred_out", user.id, utcnow()
    moved = PayGroupAssignment(customer_id=user.customer_id, pay_group_id=target.id, employee_id=employee_id, start_date=body.effective_date,
                               start_reason=body.reason, start_kind="transferred_in", created_by=user.id)
    db.add(moved)
    db.flush()
    audit(db, user, "payroll.pay_group.member_transferred", moved, request, employee_id=employee_id, from_group=group.code, to_group=target.code,
          effective_date=body.effective_date.isoformat(), reason=body.reason)
    sync_profiles(db, user.customer_id)
    return {"transferred": employee_id, "from": group.name, "to": target.name, "effective_date": body.effective_date}


@router.get("/pay-groups/{group_id}/members/{employee_id}/preview")
def member_preview(group_id: str, employee_id: str, on: date | None = None, user=Depends(readers), db=Depends(get_db)):
    """This employee's breakdown under the group's structure, from their own CTC."""
    group = group_or_404(db, user.customer_id, group_id)
    on = on or company_today(db)
    structure = structure_in_force(db, user.customer_id, group.structure_code, on)
    if structure is None:
        raise HTTPException(409, f"Salary structure {group.structure_code} has no version in force on {on.isoformat()}")
    profile = stored_profile(db, user.customer_id, employee_id)
    if ctc_of(profile) is None:
        raise HTTPException(422, "Enter CTC first")
    try:
        result = calculate(structure.components, profile.pay_amount, basis=profile.pay_basis)
    except CalculationError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {**result, "structure_code": structure.code, "structure_name": structure.name, "structure_effective_from": structure.effective_from,
            "ctc": ctc_of(profile)}


@router.get("/employees/{employee_id}/pay-groups")
def employee_pay_groups(employee_id: str, user=Depends(readers), db=Depends(get_db)):
    """Every pay group membership of one employee, newest first."""
    today = company_today(db)
    groups = {group.id: group for group in db.scalars(select(PayGroup).where(PayGroup.customer_id == user.customer_id))}
    people, profiles = employees_by_id(db, [employee_id]), profiles_for(db, user.customer_id, [employee_id])
    rows = [membership_view(row, people, profiles, today) | {"pay_group": {"id": row.pay_group_id, "name": groups[row.pay_group_id].name, "code": groups[row.pay_group_id].code}}
            for row in reversed(memberships(db, user.customer_id, employee_id))]
    current = next((row for row in rows if row["state"] == "current"), None)
    return {"current": current, "history": rows, "status": "assigned" if current else "unassigned"}
