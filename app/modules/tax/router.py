"""Employee income-tax declarations (India): regime choice, section-wise investments, proofs and
Finance verification. Limits are informational guidance configured here; payroll applies the rules."""
import secrets
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import select

from app.core.access import has_role
from app.core.imported_identity import linked_employee
from app.core.models import Document
from app.core.routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from app.modules.tax.models import TaxDeclaration

router = APIRouter(prefix="/tax-declarations", tags=["Tax declarations"])
access = require("hr", "manager", "employee", "finance", module="hrms")

# Section caps (INR per financial year) shown to employees; None means no fixed cap. Payroll and the
# client's payroll professional remain responsible for the rules actually applied.
SECTIONS = {
    "80C": ("Life insurance, PPF, ELSS, EPF, tuition fees, home-loan principal", 150000),
    "80CCD1B": ("Additional NPS contribution", 50000),
    "80D": ("Health insurance premium (self, family, parents)", 100000),
    "24B": ("Home-loan interest (self-occupied)", 200000),
    "HRA": ("House rent paid (annual)", None),
    "80E": ("Education-loan interest", None),
    "80G": ("Donations to approved funds", None),
    "80TTA": ("Savings-account interest", 10000),
}


def current_financial_year(today=None):
    today = today or date.today()
    start = today.year if today.month >= 4 else today.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


class Item(Input):
    id: str = Field(default="", max_length=40)
    section: Literal["80C", "80CCD1B", "80D", "24B", "HRA", "80E", "80G", "80TTA"]
    description: str = Field(min_length=2, max_length=300)
    declared: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    proof_document_id: str | None = Field(default=None, max_length=36)


class DeclarationInput(Input):
    financial_year: str = Field(pattern=r"^\d{4}-\d{2}$")
    regime: Literal["old", "new"]
    items: list[Item] = Field(max_length=40)
    expected_version: int | None = Field(default=None, ge=1)


class Review(Input):
    action: Literal["verify", "return"]
    approved: dict[str, Decimal] = Field(default_factory=dict)
    note: str = Field(default="", max_length=2000)
    expected_version: int = Field(ge=1)


def summary(declaration):
    totals = {}
    for item in declaration.items or []:
        totals[item["section"]] = totals.get(item["section"], Decimal(0)) + Decimal(item["declared"])
    over = {section: str(total) for section, total in totals.items() if SECTIONS[section][1] is not None and total > SECTIONS[section][1]}
    return {**view(declaration), "totals": {k: str(v) for k, v in totals.items()}, "over_limit": over}


def check_proofs(db, user, items):
    for item in items:
        if item.proof_document_id:
            proof = find(db, Document, item.proof_document_id, user.customer_id)
            if proof.owner_id != user.id or proof.domain != "hrms":
                raise HTTPException(403, "Proofs must be your own uploaded documents")


@router.get("/sections")
def sections(user=Depends(access)):
    return {"financial_year": current_financial_year(),
            "sections": [{"code": code, "label": label, "limit": limit} for code, (label, limit) in SECTIONS.items()],
            "notice": "Limits are guidance. The new regime allows only a few deductions; Finance verifies proofs before payroll uses them."}


@router.get("/mine")
def mine(user=Depends(access), db=Depends(get_db)):
    own = linked_employee(db, user, required=False)
    if not own:
        return []
    rows = db.scalars(select(TaxDeclaration).where(TaxDeclaration.customer_id == user.customer_id,
                                                   TaxDeclaration.employee_id == own["id"]).order_by(TaxDeclaration.financial_year.desc()))
    return [summary(row) for row in rows]


@router.put("/mine")
def save_mine(body: DeclarationInput, request: Request, user=Depends(access), db=Depends(get_db)):
    own = linked_employee(db, user)
    check_proofs(db, user, body.items)
    row = db.scalar(select(TaxDeclaration).where(TaxDeclaration.customer_id == user.customer_id, TaxDeclaration.employee_id == own["id"],
                                                 TaxDeclaration.financial_year == body.financial_year).with_for_update())
    if row is None:
        row = TaxDeclaration(customer_id=user.customer_id, employee_id=own["id"], owner_id=user.id, financial_year=body.financial_year)
        db.add(row)
    else:
        if body.expected_version != row.version:
            raise HTTPException(409, "Declaration changed; reload before saving")
        if row.status in ("submitted", "verified"):
            raise HTTPException(409, "This declaration is with Finance. Ask Finance to return it if you need changes")
    row.regime = body.regime
    row.items = [{"id": item.id or secrets.token_hex(6), "section": item.section, "description": item.description,
                  "declared": format(item.declared, ".2f"), "approved": None, "proof_document_id": item.proof_document_id}
                 for item in body.items]
    row.status = "draft"
    audit(db, user, "tax.declaration_saved", row, request)
    db.flush()
    return summary(row)


@router.post("/mine/{declaration_id}/submit")
def submit(declaration_id: str, request: Request, user=Depends(access), db=Depends(get_db)):
    row = find(db, TaxDeclaration, declaration_id, user.customer_id, lock=True)
    if row.owner_id != user.id:
        raise HTTPException(403, "You can submit only your own declaration")
    if row.status != "draft":
        raise HTTPException(409, "Only a draft declaration can be submitted")
    if not row.regime:
        raise HTTPException(422, "Choose a tax regime")
    row.status, row.submitted_at = "submitted", utcnow()
    # Finance verifies declarations, so Finance (and admins) are the ones to tell.
    from app.core.notifications import notify_roles
    notify_roles(db, user, ("finance", "admin"), f"{user.name} submitted tax declarations for {row.financial_year}.", "/HRMS/tax-declarations")
    audit(db, user, "tax.declaration_submitted", row, request)
    return summary(row)


@router.get("")
def review_list(financial_year: str = Query("", max_length=7), status: str = Query("", max_length=20),
                user=Depends(require("finance", module="hrms")), db=Depends(get_db)):
    from app.data.imported import table
    query = select(TaxDeclaration).where(TaxDeclaration.customer_id == user.customer_id, TaxDeclaration.status != "draft")
    if financial_year:
        query = query.where(TaxDeclaration.financial_year == financial_year)
    if status:
        query = query.where(TaxDeclaration.status == status)
    rows = db.scalars(query.order_by(TaxDeclaration.submitted_at.desc())).all()
    employees = table(db, "Employee")
    names = {r[0]: (r[1], f"{r[2]} {r[3]}".strip()) for r in db.execute(select(employees.c.id, employees.c.employeeCode,
             employees.c.firstName, employees.c.lastName).where(employees.c.id.in_([row.employee_id for row in rows])))}
    return [{**summary(row), "employee": {"code": names.get(row.employee_id, ("", ""))[0], "name": names.get(row.employee_id, ("", ""))[1]}} for row in rows]


@router.post("/{declaration_id}/review")
def review(declaration_id: str, body: Review, request: Request, user=Depends(require("finance", module="hrms")), db=Depends(get_db)):
    row = find(db, TaxDeclaration, declaration_id, user.customer_id, lock=True)
    if row.owner_id == user.id:
        raise HTTPException(403, "Another Finance user must review your declaration")
    if row.version != body.expected_version:
        raise HTTPException(409, "Declaration changed; reload before reviewing")
    if row.status != "submitted":
        raise HTTPException(409, "Only submitted declarations can be reviewed")
    if body.action == "return":
        if len(body.note.strip()) < 3:
            raise HTTPException(422, "Tell the employee what to change")
        row.status = "draft"
    else:
        items = []
        for item in row.items:
            approved = body.approved.get(item["id"], Decimal(item["declared"]))
            if approved < 0 or approved > Decimal(item["declared"]):
                raise HTTPException(422, "Approved amounts must be between zero and the declared amount")
            items.append({**item, "approved": format(approved, ".2f")})
        row.items, row.status = items, "verified"
    row.reviewed_by, row.reviewed_at, row.review_note = user.id, utcnow(), body.note.strip() or None
    from app.core.notifications import deliver
    deliver(db, user, row.owner_id, f"Your {row.financial_year} tax declaration was "
            f"{'verified' if body.action == 'verify' else 'returned for changes'}.", "/HRMS/tax-declarations")
    audit(db, user, f"tax.declaration_{'verified' if body.action == 'verify' else 'returned'}", row, request)
    return summary(row)


@router.get("/{declaration_id}/proofs/{document_id}")
def proof(declaration_id: str, document_id: str, request: Request, user=Depends(access), db=Depends(get_db)):
    """Finance reads proofs attached to declarations without gaining access to other HR documents."""
    row = find(db, TaxDeclaration, declaration_id, user.customer_id)
    if row.owner_id != user.id and not has_role(user, "finance", "admin"):
        raise HTTPException(404, "Proof not found")
    if document_id not in {item.get("proof_document_id") for item in row.items or []}:
        raise HTTPException(404, "Proof not found")
    record = find(db, Document, document_id, user.customer_id)
    from app.core.object_storage import download
    from urllib.parse import quote
    content = download(request.app.state.settings, record.storage_key)

    def chunks():
        try:
            yield from content.iter_chunks(chunk_size=65536)
        finally:
            content.close()
    audit(db, user, "tax.proof_downloaded", row, request, document_id=document_id)
    return StreamingResponse(chunks(), media_type="application/octet-stream",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(record.filename)}"})



