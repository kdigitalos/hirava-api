"""Payroll masters: the statutory rule master (maker-checker, versioned, effective-dated) and each employee's
payroll and statutory profile. Identity and bank numbers are masked in every response."""
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query, Request
from pydantic import Field, ValidationError, model_validator
from sqlalchemy import func, select

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from .models import EmployeePayrollProfile, SalaryStructure, StatutoryRule
from .statutory import DEFAULTS, REVIEW, TYPES, RuleType, effective_rule, rule_key, validated_params

router = APIRouter(prefix="/api/payroll", tags=["Payroll masters"])
# Finance can read the masters; Payroll Managers maintain and approve them. Administrators pass every check.
readers = require("payroll_manager", "finance", module="hrms")
managers = require("payroll_manager", module="hrms")


class RuleInput(Input):
    rule_type: RuleType
    name: str = Field(min_length=2, max_length=160)
    state: str | None = Field(default=None, max_length=60)
    employee_category: str | None = Field(default=None, max_length=60)
    params: dict
    effective_from: date
    effective_to: date | None = None
    source_reference: str = Field(min_length=3, max_length=500)
    change_reason: str = Field(min_length=3, max_length=1000)

    @model_validator(mode="after")
    def consistent(self):
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("Effective to must be on or after effective from")
        if TYPES[self.rule_type][2] and not (self.state or "").strip():
            raise ValueError(f"{self.rule_type} rules are state specific; choose a state")
        return self


class RuleRevision(Input):
    params: dict
    effective_from: date
    source_reference: str = Field(min_length=3, max_length=500)
    change_reason: str = Field(min_length=3, max_length=1000)


class Decision(Input):
    reason: str = Field(default="", max_length=1000)


def params_or_422(rule_type, params):
    try:
        return validated_params(rule_type, params)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(part) for part in error['loc']) or 'params'}: {error['msg']}" for error in exc.errors()[:5])
        raise HTTPException(422, f"Invalid {rule_type} settings - {problems}") from exc


def rule_view(rule):
    return {**view(rule), "type_label": TYPES[rule.rule_type][1]}


@router.get("/rules/types")
def rule_types(user=Depends(readers)):
    return [{"type": key, "label": label, "state_specific": state, "fields": model.model_json_schema()}
            for key, (model, label, state) in TYPES.items()]


@router.get("/rules")
def rules(rule_type: str = Query("", max_length=30), status: str = Query("", max_length=20), user=Depends(readers), db=Depends(get_db)):
    query = select(StatutoryRule).where(StatutoryRule.customer_id == user.customer_id)
    if rule_type:
        query = query.where(StatutoryRule.rule_type == rule_type)
    if status:
        query = query.where(StatutoryRule.status == status)
    return [rule_view(rule) for rule in db.scalars(query.order_by(StatutoryRule.rule_type, StatutoryRule.rule_key, StatutoryRule.rule_version.desc()))]


@router.get("/rules/effective")
def effective(rule_type: RuleType, on: date, state: str | None = Query(None, max_length=60), user=Depends(readers), db=Depends(get_db)):
    rule = effective_rule(db, user.customer_id, rule_type, on, state=state)
    if rule is None:
        raise HTTPException(404, f"No approved {rule_type} rule is in force on {on.isoformat()}")
    return rule_view(rule)


def new_version(db, user, request, key, rule_type, name, state, category, params, effective_from, effective_to, source, reason):
    latest = db.scalar(select(func.max(StatutoryRule.rule_version)).where(StatutoryRule.customer_id == user.customer_id, StatutoryRule.rule_key == key))
    if db.scalar(select(StatutoryRule.id).where(StatutoryRule.customer_id == user.customer_id, StatutoryRule.rule_key == key,
                                                StatutoryRule.status == "draft")):
        raise HTTPException(409, "A draft of this rule is already waiting for approval")
    rule = StatutoryRule(customer_id=user.customer_id, rule_key=key, rule_type=rule_type, name=name, state=state, employee_category=category,
                         params=params, effective_from=effective_from, effective_to=effective_to, rule_version=(latest or 0) + 1,
                         status="draft", source_reference=source, change_reason=reason, created_by=user.id)
    db.add(rule)
    audit(db, user, "payroll.rule.drafted", rule, request, rule_key=key, rule_version=rule.rule_version,
          effective_from=effective_from.isoformat(), reason=reason, new_value=params)
    return rule


@router.post("/rules", status_code=201)
def create_rule(body: RuleInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    params = params_or_422(body.rule_type, body.params)
    state = (body.state or "").strip() or None
    category = (body.employee_category or "").strip() or None
    key = rule_key(body.rule_type, state, category, params)
    if db.scalar(select(StatutoryRule.id).where(StatutoryRule.customer_id == user.customer_id, StatutoryRule.rule_key == key)):
        raise HTTPException(409, "This rule already exists; create a new version of it instead")
    return rule_view(new_version(db, user, request, key, body.rule_type, body.name, state, category, params,
                                 body.effective_from, body.effective_to, body.source_reference, body.change_reason))


@router.post("/rules/{rule_id}/revise", status_code=201)
def revise(rule_id: str, body: RuleRevision, request: Request, user=Depends(managers), db=Depends(get_db)):
    base = find(db, StatutoryRule, rule_id, user.customer_id)
    params = params_or_422(base.rule_type, body.params)
    if rule_key(base.rule_type, base.state, base.employee_category, params) != base.rule_key:
        raise HTTPException(422, "A new version cannot change what the rule applies to; create a separate rule instead")
    return rule_view(new_version(db, user, request, base.rule_key, base.rule_type, base.name, base.state, base.employee_category,
                                 params, body.effective_from, None, body.source_reference, body.change_reason))


@router.patch("/rules/{rule_id}")
def edit_draft(rule_id: str, body: RuleRevision, request: Request, user=Depends(managers), db=Depends(get_db)):
    rule = find(db, StatutoryRule, rule_id, user.customer_id, lock=True)
    if rule.status != "draft":
        raise HTTPException(409, "Approved rules cannot be edited; create a new version with a new effective date")
    params = params_or_422(rule.rule_type, body.params)
    if rule_key(rule.rule_type, rule.state, rule.employee_category, params) != rule.rule_key:
        raise HTTPException(422, "Editing cannot change what the rule applies to")
    old = rule.params
    rule.params, rule.effective_from = params, body.effective_from
    rule.source_reference, rule.change_reason, rule.modified_at = body.source_reference, body.change_reason, utcnow()
    audit(db, user, "payroll.rule.edited", rule, request, reason=body.change_reason, old_value=old, new_value=params)
    return rule_view(rule)


@router.post("/rules/{rule_id}/approve")
def approve(rule_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    rule = find(db, StatutoryRule, rule_id, user.customer_id, lock=True)
    if rule.status != "draft":
        raise HTTPException(409, "Only draft rules can be approved")
    own = rule.created_by == user.id
    if own and not has_role(user, "admin"):
        raise HTTPException(403, "Another Payroll Manager or an administrator must approve a rule you drafted")
    previous = db.scalars(select(StatutoryRule).where(StatutoryRule.customer_id == user.customer_id, StatutoryRule.rule_key == rule.rule_key,
                                                     StatutoryRule.status == "active", StatutoryRule.id != rule.id).with_for_update()).all()
    for older in previous:
        if older.effective_from >= rule.effective_from:
            raise HTTPException(409, f"Version {older.rule_version} already starts on {older.effective_from.isoformat()}; "
                                     "a new version must start after the current one")
        if older.effective_to is None or older.effective_to >= rule.effective_from:
            older.effective_to, older.modified_at = rule.effective_from - timedelta(days=1), utcnow()
            audit(db, user, "payroll.rule.superseded", older, request, effective_to=older.effective_to.isoformat(), superseded_by=rule.id)
    rule.status, rule.approved_by, rule.approved_at, rule.self_approved = "active", user.id, utcnow(), own
    audit(db, user, "payroll.rule.approved", rule, request, rule_key=rule.rule_key, rule_version=rule.rule_version,
          self_approved=own, reason=body.reason or None)
    return rule_view(rule)


@router.post("/rules/{rule_id}/reject")
def reject(rule_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    rule = find(db, StatutoryRule, rule_id, user.customer_id, lock=True)
    if rule.status != "draft":
        raise HTTPException(409, "Only draft rules can be rejected")
    if len(body.reason.strip()) < 3:
        raise HTTPException(422, "Give a reason for rejecting the rule")
    rule.status, rule.modified_at = "rejected", utcnow()
    audit(db, user, "payroll.rule.rejected", rule, request, reason=body.reason.strip())
    return rule_view(rule)


@router.post("/rules/{rule_id}/deactivate")
def deactivate(rule_id: str, body: Decision, request: Request, user=Depends(managers), db=Depends(get_db)):
    rule = find(db, StatutoryRule, rule_id, user.customer_id, lock=True)
    if rule.status != "active":
        raise HTTPException(409, "Only approved rules can be deactivated")
    if len(body.reason.strip()) < 3:
        raise HTTPException(422, "Give a reason for deactivating the rule")
    rule.status, rule.modified_at = "inactive", utcnow()
    audit(db, user, "payroll.rule.deactivated", rule, request, reason=body.reason.strip())
    return rule_view(rule)


@router.post("/rules/load-defaults")
def load_defaults(request: Request, user=Depends(managers), db=Depends(get_db)):
    """Adds standard Indian starting values as drafts for rules that do not exist yet. Nothing is applied until approved."""
    created = []
    for rule_type, name, state, starts, params, source in DEFAULTS:
        params = validated_params(rule_type, params)
        key = rule_key(rule_type, state, None, params)
        if db.scalar(select(StatutoryRule.id).where(StatutoryRule.customer_id == user.customer_id, StatutoryRule.rule_key == key)):
            continue
        created.append(new_version(db, user, request, key, rule_type, name, state, None, params, starts, None,
                                   f"{source}. {REVIEW}", "Initial statutory configuration"))
    return {"created": len(created), "rules": [rule_view(rule) for rule in created]}


# ---- Employee payroll profiles -------------------------------------------------------------------------

Text = Annotated[str | None, Field(default=None, max_length=160)]


class ProfileInput(Input):
    employment_type: Literal["permanent", "fixed_term", "contract", "module_contract", "consultant"] = "permanent"
    state: str | None = Field(default=None, max_length=60)
    work_location: Text
    project: Text
    client: Text
    payroll_group: str | None = Field(default=None, max_length=60)
    confirmation_date: date | None = None
    structure_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    pay_basis: Literal["gross", "ctc", "fixed", "basic"] = "gross"
    pay_amount: Decimal | None = Field(default=None, gt=0, le=999999999, max_digits=12, decimal_places=2)
    pf_applicable: bool = True
    pf_wage_mode: Literal["ceiling", "full"] = "ceiling"
    eps_applicable: bool = True
    international_worker: bool = False
    esi_applicable: bool = True
    pt_applicable: bool = True
    pt_state: str | None = Field(default=None, max_length=60)
    lwf_applicable: bool = True
    gratuity_applicable: bool = True
    tds_applicable: bool = True
    gender: Literal["male", "female", "other"] | None = None
    date_of_birth: date | None = None
    # Leave PAN or account number out to keep the stored value; send an empty string to clear it.
    pan: str | None = Field(default=None, pattern=r"^$|^[A-Z]{5}[0-9]{4}[A-Z]$")
    aadhaar_status: Literal["linked", "not_linked", "not_provided"] | None = None
    uan: str | None = Field(default=None, pattern=r"^$|^\d{12}$")
    esic_number: str | None = Field(default=None, pattern=r"^$|^\d{10}(\d{7})?$")
    bank_name: str | None = Field(default=None, max_length=120)
    bank_account: str | None = Field(default=None, pattern=r"^$|^\d{6,18}$")
    ifsc: str | None = Field(default=None, pattern=r"^$|^[A-Z]{4}0[A-Z0-9]{6}$")
    account_holder: Text
    reason: str = Field(min_length=3, max_length=1000)
    expected_version: int | None = Field(default=None, ge=1)


SECRET = ("pan", "bank_account")
FIELDS = [name for name in ProfileInput.model_fields if name not in ("reason", "expected_version")]


def masked(value, keep=4):
    return None if not value else "X" * max(len(value) - keep, 0) + value[-keep:]


def profile_view(profile):
    if profile is None:
        return None
    data = {name: getattr(profile, name) for name in FIELDS}
    data.update(pan=masked(profile.pan), bank_account=masked(profile.bank_account),
                pay_amount=None if profile.pay_amount is None else format(profile.pay_amount, ".2f"))
    return {"id": profile.id, "employee_id": profile.employee_id, "version": profile.version,
            "updated_at": profile.updated_at, **data}


def profile_warnings(db, customer_id, profile, on):
    """Section 46 checks that can be made before a payroll run."""
    if profile is None:
        return ["Payroll profile not set up"]
    warnings = []
    if not profile.structure_code:
        warnings.append("No salary structure assigned")
    elif not db.scalar(select(SalaryStructure.id).where(SalaryStructure.customer_id == customer_id, SalaryStructure.code == profile.structure_code,
                                                        SalaryStructure.effective_from <= on)):
        warnings.append(f"Salary structure {profile.structure_code} has no version in force")
    if profile.pay_amount is None:
        warnings.append("Salary amount missing")
    if profile.tds_applicable and not profile.pan:
        warnings.append("PAN missing")
    if not (profile.bank_account and profile.ifsc):
        warnings.append("Bank account or IFSC missing")
    if profile.pf_applicable:
        if not profile.uan:
            warnings.append("UAN missing")
        if not effective_rule(db, customer_id, "PF", on):
            warnings.append("PF rule not configured")
    if profile.esi_applicable and not effective_rule(db, customer_id, "ESI", on):
        warnings.append("ESI rule not configured")
    pt_state = profile.pt_state or profile.state
    if profile.pt_applicable:
        if not pt_state:
            warnings.append("Professional tax state missing")
        elif not effective_rule(db, customer_id, "PT", on, state=pt_state):
            warnings.append(f"Professional tax rule missing for {pt_state}")
    if profile.state and not effective_rule(db, customer_id, "MIN_WAGE", on, state=profile.state):
        warnings.append(f"Minimum wage not configured for {profile.state}")
    return warnings


def employees_with_profiles(db, customer_id):
    from app.data.imported import table
    employees = table(db, "Employee")
    rows = db.execute(select(employees.c.id, employees.c.employeeCode, employees.c.firstName, employees.c.lastName, employees.c.status,
                             employees.c.hireDate, employees.c.employmentType).where(employees.c.status != "TERMINATED")
                      .order_by(employees.c.employeeCode)).all()
    profiles = {profile.employee_id: profile for profile in db.scalars(select(EmployeePayrollProfile).where(
        EmployeePayrollProfile.customer_id == customer_id, EmployeePayrollProfile.employee_id.in_([row[0] for row in rows])))}
    return rows, profiles


@router.get("/employees")
def employees(user=Depends(readers), db=Depends(get_db)):
    today = date.today()
    rows, profiles = employees_with_profiles(db, user.customer_id)
    return [{"employee_id": row[0], "code": row[1], "name": f"{row[2]} {row[3]}".strip(), "status": row[4],
             "hire_date": row[5].isoformat()[:10] if row[5] else None, "profile": profile_view(profiles.get(row[0])),
             "warnings": profile_warnings(db, user.customer_id, profiles.get(row[0]), today)} for row in rows]


def employee_or_404(db, employee_id):
    from app.data.imported import find as find_imported
    return find_imported(db, "Employee", employee_id)


def stored_profile(db, customer_id, employee_id, lock=False):
    query = select(EmployeePayrollProfile).where(EmployeePayrollProfile.customer_id == customer_id, EmployeePayrollProfile.employee_id == employee_id)
    return db.scalar(query.with_for_update() if lock else query)


@router.get("/employees/{employee_id}/profile")
def get_profile(employee_id: str, user=Depends(readers), db=Depends(get_db)):
    employee_or_404(db, employee_id)
    profile = stored_profile(db, user.customer_id, employee_id)
    return {"profile": profile_view(profile), "warnings": profile_warnings(db, user.customer_id, profile, date.today())}


@router.put("/employees/{employee_id}/profile")
def save_profile(employee_id: str, body: ProfileInput, request: Request, user=Depends(managers), db=Depends(get_db)):
    employee_or_404(db, employee_id)
    profile = stored_profile(db, user.customer_id, employee_id, lock=True)
    if profile is None:
        profile = EmployeePayrollProfile(customer_id=user.customer_id, employee_id=employee_id)
        db.add(profile)
        before = {}
    else:
        if body.expected_version != profile.version:
            raise HTTPException(409, "Payroll profile changed; reload before saving")
        before = profile_view(profile)
    from .pay_groups import managed_group
    group = managed_group(db, user.customer_id, employee_id)
    if group and ((body.structure_code is not None and body.structure_code != profile.structure_code)
                  or (body.payroll_group is not None and body.payroll_group != profile.payroll_group)):
        raise HTTPException(409, f"{group.name} sets this employee's salary structure; change it under Payroll → Pay groups")
    if body.structure_code and not db.scalar(select(SalaryStructure.id).where(SalaryStructure.customer_id == user.customer_id,
                                                                              SalaryStructure.code == body.structure_code)):
        raise HTTPException(422, f"Salary structure {body.structure_code} does not exist")
    values = body.model_dump(include=set(FIELDS), exclude_unset=True)
    if group:
        values.pop("structure_code", None), values.pop("payroll_group", None)
    for name, value in values.items():
        if isinstance(value, str):
            value = value.strip() or None
        setattr(profile, name, value)
    profile.updated_by, profile.updated_at = user.id, utcnow()
    db.flush()
    after = profile_view(profile)
    changes = {name: {"old": before.get(name), "new": after[name]} for name in FIELDS if before.get(name) != after[name]}
    audit(db, user, "payroll.profile.saved", profile, request, employee_id=employee_id, reason=body.reason,
          changes={name: {key: (str(value) if value is not None else None) for key, value in change.items()} for name, change in changes.items()})
    return {"profile": after, "warnings": profile_warnings(db, user.customer_id, profile, date.today())}


@router.get("/me")
def my_payroll(user=Depends(require("employee", "manager", "hr", "finance", "payroll_manager", module="hrms")), db=Depends(get_db)):
    """Employees see their own salary structure and statutory details, masked."""
    own = linked_employee(db, user, required=False)
    if not own:
        return {"profile": None, "structure": None}
    profile = stored_profile(db, user.customer_id, own["id"])
    structure = None
    if profile and profile.structure_code and profile.pay_amount:
        version = db.scalar(select(SalaryStructure).where(SalaryStructure.customer_id == user.customer_id, SalaryStructure.code == profile.structure_code,
                                                          SalaryStructure.effective_from <= date.today()).order_by(SalaryStructure.effective_from.desc()).limit(1))
        if version:
            from .engine import CalculationError, calculate
            try:
                structure = {"name": version.name, "effective_from": version.effective_from,
                             **calculate(version.components, profile.pay_amount, basis=profile.pay_basis)}
            except CalculationError:
                structure = None
    return {"profile": profile_view(profile), "structure": structure}
