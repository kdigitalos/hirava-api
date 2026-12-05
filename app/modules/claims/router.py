from datetime import date
from decimal import Decimal
from typing import Literal
from fastapi import Depends, HTTPException, Query, Request
from pydantic import Field, field_validator
from sqlalchemy.orm import Session
from app.core.access import has_role
from app.core.routing import APIRouter
from app.core.schemas import Input
from app.core.models import Document, User
from app.core.security import require
from app.core.service import audit, find, rows, view, state_is
from app.data.database import get_db, utcnow
from .models import ExpenseClaim

router = APIRouter(prefix="/hrms/claims", tags=["Reimbursements"])
access = require("hr", "manager", "employee", "finance", module="hrms")


class ClaimInput(Input):
    category: str = Field(min_length=1, max_length=100)
    expense_type: str = Field(min_length=1, max_length=150)
    expense_date: date
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(pattern="^[A-Z]{3}$")
    description: str = Field(min_length=3, max_length=5000)
    receipt_id: str | None = None

    @field_validator("expense_date")
    @classmethod
    def actual_expense(cls, value):
        from app.core.business_time import default_today
        if value > default_today():
            raise ValueError("Expense date cannot be in the future")
        return value


class ClaimEdit(ClaimInput):
    expected_version: int = Field(ge=1)


class ClaimAction(Input):
    action: Literal["submit", "withdraw", "approve", "reject", "pay"]
    expected_version: int = Field(ge=1)
    reason: str = Field(default="", max_length=2000)
    payment_reference: str = Field(default="", max_length=100)


# draft -> pending_manager (when the requester has a reporting manager) -> pending -> approved -> paid
REVIEWABLE = ("pending_manager", "pending", "approved", "paid", "rejected")


def reporting_manager(db, user):
    """Login account of the requester's reporting manager in the employee directory, if any."""
    from app.core.imported_identity import linked_employee
    from app.data.imported import find as find_imported
    from app.data.imported import has_table, table
    from app.modules.offboarding.service import linked_account
    if not has_table(db, table(db, "Employee")):
        return None
    own = linked_employee(db, user, required=False)
    manager = own and own["reportsToEmployeeId"] and find_imported(db, "Employee", own["reportsToEmployeeId"], required=False)
    account = manager and linked_account(db, manager, user.customer_id)
    return account if account is not None and account.active and account.id != user.id else None


def own(record, user):
    if record.requester_id != user.id:
        raise HTTPException(403, "Only the requester can change this claim")


def version(record, expected):
    if record.version != expected:
        raise HTTPException(409, "Claim changed; reload before continuing")


def values(body, user, db):
    data = body.model_dump(exclude={"expected_version"})
    data["amount"] = format(body.amount, ".2f")
    if body.receipt_id:
        receipt = find(db, Document, body.receipt_id, user.customer_id)
        if receipt.owner_id != user.id or receipt.domain != "hrms":
            raise HTTPException(403, "Receipt must be your own HRMS document")
    return data


def result(db, record):
    data = view(record)
    from app.core.imported_identity import person_name
    data["requester_name"] = person_name(db, db.get(User, record.requester_id))
    data["manager_name"] = person_name(db, db.get(User, record.manager_id)) if record.manager_id else None
    return data


@router.get("")
def list_claims(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                scope: Literal["mine", "team", "review"] = "mine", user=Depends(access), db: Session = Depends(get_db)):
    if scope == "review" and not has_role(user, "admin", "hr", "finance"):
        raise HTTPException(403, "HR or Finance access required")
    conditions = {"review": [ExpenseClaim.status.in_(REVIEWABLE)],
                  "team": [ExpenseClaim.manager_id == user.id, ExpenseClaim.status.in_(REVIEWABLE)],
                  "mine": [ExpenseClaim.requester_id == user.id]}[scope]
    return [result(db, row) for row in rows(db, ExpenseClaim, user.customer_id, offset, limit, *conditions)]


@router.post("", status_code=201)
def create_claim(body: ClaimInput, request: Request, user=Depends(access), db: Session = Depends(get_db)):
    record = ExpenseClaim(customer_id=user.customer_id, requester_id=user.id, **values(body, user, db))
    db.add(record)
    audit(db, user, "claim.created", record, request)
    return view(record)


@router.patch("/{record_id}")
def edit_claim(record_id: str, body: ClaimEdit, request: Request, user=Depends(access), db: Session = Depends(get_db)):
    record = find(db, ExpenseClaim, record_id, user.customer_id, lock=True)
    own(record, user)
    version(record, body.expected_version)
    state_is(record, "draft")
    for key, value in values(body, user, db).items():
        setattr(record, key, value)
    audit(db, user, "claim.edited", record, request)
    return view(record)


@router.post("/{record_id}/actions")
def claim_action(record_id: str, body: ClaimAction, request: Request, user=Depends(access), db: Session = Depends(get_db)):
    record = find(db, ExpenseClaim, record_id, user.customer_id, lock=True)
    version(record, body.expected_version)
    from app.core.notifications import deliver, notify_roles
    if body.action in {"submit", "withdraw"}:
        own(record, user)
        if body.action == "submit":
            state_is(record, "draft")
            manager = reporting_manager(db, user)
            from app.modules.approvals.service import rules
            claim_rules = rules(db, user.customer_id).claims
            if claim_rules.manager_step == "never" or (claim_rules.manager_step == "above_amount"
                                                       and Decimal(record.amount) <= claim_rules.manager_threshold):
                manager = None
            record.manager_id = manager.id if manager else None
            record.status = "pending_manager" if manager else "pending"
            if manager:
                deliver(db, user, manager.id, f"{user.name} submitted an expense claim for your approval.",
                        "/HRMS/Employee/team-leave-approvals")
            else:
                notify_roles(db, user, ("finance", "hr", "admin"), f"{user.name} submitted an expense claim for review.",
                             "/HRMS/Admin/EmployeeSelfService/reimbursements-claims")
        else:
            if record.status not in ("pending_manager", "pending"):
                raise HTTPException(409, "Only claims waiting for approval can be withdrawn")
            record.status = "draft"
    elif body.action == "pay":
        if not has_role(user, "finance", "admin") or record.requester_id == user.id:
            raise HTTPException(403, "A different Finance or admin user must record the payment")
        state_is(record, "approved")
        if len(body.payment_reference.strip()) < 3:
            raise HTTPException(422, "Record the payment reference")
        record.status, record.paid_by, record.paid_at = "paid", user.id, utcnow()
        record.payment_reference = body.payment_reference.strip()
        deliver(db, user, record.requester_id, "Your approved expense claim was paid.", "/HRMS/Employee/reimbursements-claims")
    else:
        if record.requester_id == user.id:
            raise HTTPException(403, "A different reviewer is required")
        # Approval is one click; a rejection must tell the employee why.
        if body.action == "reject" and len(body.reason.strip()) < 3:
            raise HTTPException(422, "Record a reason for the rejection")
        if record.status == "pending_manager":
            # The reporting manager decides first; HR or admin may step in when the manager is unavailable.
            if record.manager_id != user.id and not has_role(user, "hr", "admin"):
                raise HTTPException(403, "Only the requester's reporting manager can review this claim now")
            record.manager_reviewed_by, record.manager_reason = user.id, body.reason
            record.status = "pending" if body.action == "approve" else "rejected"
            if record.status == "pending":
                notify_roles(db, user, ("finance", "hr", "admin"), "An expense claim approved by a manager needs Finance review.",
                                 "/HRMS/Admin/EmployeeSelfService/reimbursements-claims")
        else:
            if not has_role(user, "finance", "hr", "admin"):
                raise HTTPException(403, "A different Finance, HR or admin reviewer is required")
            state_is(record, "pending")
            record.status = "approved" if body.action == "approve" else "rejected"
            record.reviewed_by, record.decision_reason = user.id, body.reason
        deliver(db, user, record.requester_id, f"Your expense claim was {record.status.replace('pending', 'approved by your manager')}.",
                "/HRMS/Employee/reimbursements-claims")
    audit(db, user, f"claim.{body.action}", record, request, reason=body.reason)
    return view(record)
