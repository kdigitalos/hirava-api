from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from fastapi import Depends, HTTPException, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.core.compatibility_routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db
from .engine import calculate, calculate_split, CalculationError
from .models import SalaryStructure

router = APIRouter(prefix="/api/payroll", tags=["Payroll"])
# Salary structures are payroll data for Finance and Payroll Managers; administrators pass every role check.
access = require("finance", "payroll_manager", module="hrms")


Flag = Literal["yes", "no", "conditional"]
Optional = Annotated[Decimal | None, Field(default=None, ge=0, le=999999999, max_digits=12, decimal_places=2)]


class CalcSpec(Input):
    type: Literal["fixed", "pct_basic", "pct_gross", "pct_fixed", "pct_variable", "balance", "formula"]
    value: Decimal | None = Field(default=None, ge=0, le=999999999, max_digits=12, decimal_places=4)
    period: Literal["monthly", "annual"] = "monthly"


class Component(Input):
    """Salary component master entry. Calculation type is expressed by the formula: a fixed amount ("1600"),
    a percentage of another component ("BASIC * 0.40", "GROSS * 0.50", "CTC * 0.40 / 12") or a balance
    ("GROSS - BASIC - HRA")."""
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["earning", "deduction", "employer", "reimbursement", "benefit", "variable"]
    formula: str = Field(min_length=1, max_length=300)
    taxable: Literal["yes", "no", "partial"] = "yes"
    in_gross: bool = True
    in_ctc: bool = True
    # Labour Code wage treatment: included in wages, or an excluded allowance subject to the 50% rule.
    wage: Literal["included", "excluded", "conditional"] = "included"
    pf: Flag = "conditional"
    esi: Flag = "yes"
    gratuity: Flag = "conditional"
    min_amount: Optional
    max_amount: Optional
    rounding: Literal["none", "rupee", "half"] = "none"
    allow_negative: bool = False
    # Variable pay (bonus, incentive) is part of CTC but not of fixed pay.
    variable: bool = False
    # Switched-off components stay in the structure but pay nothing.
    enabled: bool = True
    # How the builder composed the formula (fixed amount, % of basic, % of fixed CTC, balancing...), so it can be edited again.
    calc: CalcSpec | None = None
    effective_to: date | None = None


class Definition(Input):
    components: list[Component] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def valid_codes(self):
        codes = [item.code for item in self.components]
        if len(set(codes)) != len(codes) or set(codes) & {"GROSS", "CTC", "FIXED", "VARIABLE", "BASIC_INPUT", "MIN", "MAX", "ROUND", "CEILING", "FLOOR"}:
            raise ValueError("Component codes must be unique and cannot use reserved formula names")
        if not any(item.kind == "earning" and item.enabled for item in self.components):
            raise ValueError("Include at least one earnings component")
        return self


class Preview(Definition):
    # Monthly gross, annual CTC, annual fixed pay or monthly basic, depending on the calculation method.
    # The "split" method uses annual_ctc / fixed_ctc / variable_ctc / variable_percent instead.
    monthly_gross: Decimal | None = Field(default=None, gt=0, le=999999999, max_digits=11, decimal_places=2)
    basis: Literal["gross", "ctc", "fixed", "basic", "split"] = "gross"
    annual_ctc: Decimal | None = Field(default=None, gt=0, le=9999999999, max_digits=12, decimal_places=2)
    fixed_ctc: Decimal | None = Field(default=None, gt=0, le=9999999999, max_digits=12, decimal_places=2)
    variable_ctc: Decimal | None = Field(default=None, ge=0, le=9999999999, max_digits=12, decimal_places=2)
    variable_percent: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)

    @model_validator(mode="after")
    def amount_given(self):
        if self.basis != "split" and self.monthly_gross is None:
            raise ValueError("Enter the amount to calculate from")
        return self


class Create(Preview):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    name: str = Field(min_length=1, max_length=160)
    effective_from: date
    reason: str = Field(min_length=3, max_length=1000)


def preview(body):
    components = [item.model_dump(mode="json", exclude_unset=True) for item in body.components]
    try:
        if body.basis == "split":
            return calculate_split(components, annual_ctc=body.annual_ctc, fixed_ctc=body.fixed_ctc, variable_ctc=body.variable_ctc,
                                   variable_percent=body.variable_percent)
        return calculate(components, body.monthly_gross, basis=body.basis)
    except CalculationError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/structures")
def structures(user=Depends(access), db=Depends(get_db)):
    return [view(row) for row in db.scalars(select(SalaryStructure).where(
        SalaryStructure.customer_id == user.customer_id).order_by(SalaryStructure.code, SalaryStructure.effective_from.desc()))]


@router.post("/preview")
def preview_structure(body: Preview, user=Depends(access)):
    return preview(body)


@router.post("/structures", status_code=201)
def create_structure(body: Create, request: Request, user=Depends(access), db=Depends(get_db)):
    preview(body)
    record = SalaryStructure(customer_id=user.customer_id, created_by=user.id,
        **body.model_dump(mode="json", exclude={"monthly_gross", "basis", "effective_from", "components", "annual_ctc", "fixed_ctc", "variable_ctc", "variable_percent"}),
        effective_from=body.effective_from,
        components=[item.model_dump(mode="json", exclude_unset=True) for item in body.components])
    db.add(record)
    try:
        audit(db, user, "payroll.structure.created", record, request, reason=body.reason,
              code=body.code, effective_from=body.effective_from.isoformat())
    except IntegrityError as exc:
        raise HTTPException(409, "This structure code already has a version starting on that date") from exc
    return view(record)


@router.post("/structures/{record_id}/preview")
def preview_saved(record_id: str, monthly_gross: Annotated[Decimal, Query(gt=0, le=999999999, max_digits=11, decimal_places=2)], as_of: date,
                  basis: Literal["gross", "ctc", "fixed", "basic"] = "gross", user=Depends(access), db=Depends(get_db)):
    record = find(db, SalaryStructure, record_id, user.customer_id)
    effective = db.scalar(select(SalaryStructure).where(SalaryStructure.customer_id == user.customer_id,
        SalaryStructure.code == record.code, SalaryStructure.effective_from <= as_of)
        .order_by(SalaryStructure.effective_from.desc()).limit(1))
    if effective is None:
        raise HTTPException(422, "No structure version is effective on this date")
    result = preview(Preview(components=effective.components, monthly_gross=monthly_gross, basis=basis))
    return {**result, "structure_id": effective.id, "effective_from": effective.effective_from}
