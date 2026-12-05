"""Statutory rule master: parameter shapes per rule type, standard starting values and effective-date lookup.

Nothing here is applied until an authorised user approves it. The starting values reflect commonly published
Indian rates as of 2026 and are loaded as drafts marked for review by the organisation's payroll professional."""
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select

from .models import StatutoryRule

Money = Annotated[Decimal, Field(ge=0, le=999999999, max_digits=12, decimal_places=2)]
Rate = Annotated[Decimal, Field(ge=0, le=100, max_digits=6, decimal_places=3)]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PF(Params):
    employee_rate: Rate
    employer_rate: Rate
    eps_rate: Rate
    wage_ceiling: Money
    eps_wage_ceiling: Money
    edli_rate: Rate
    edli_wage_ceiling: Money
    admin_charge_rate: Rate
    rounding: Literal["nearest", "up", "down"] = "nearest"


class ESI(Params):
    employee_rate: Rate
    employer_rate: Rate
    eligibility_ceiling: Money
    # Contribution periods start in these months; eligibility is fixed for the whole period.
    period_start_months: list[int] = Field(default=[4, 10], min_length=1, max_length=12)


class Slab(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min: Money
    max: Decimal | None = Field(default=None, ge=0, le=999999999, max_digits=12, decimal_places=2)
    amount: Money
    gender: Literal["male", "female"] | None = None
    # Month number -> amount for months that differ (for example February in Maharashtra).
    month_amounts: dict[str, Decimal] = Field(default_factory=dict)


class PT(Params):
    frequency: Literal["monthly", "half_yearly", "annual"] = "monthly"
    deduction_months: list[int] = Field(default_factory=list, max_length=12)
    annual_maximum: Decimal | None = Field(default=None, ge=0, le=999999, max_digits=9, decimal_places=2)
    slabs: list[Slab] = Field(min_length=1, max_length=40)


class LWF(Params):
    employee_amount: Money
    employer_amount: Money
    deduction_months: list[int] = Field(min_length=1, max_length=12)
    wage_ceiling: Decimal | None = Field(default=None, ge=0, le=999999999, max_digits=12, decimal_places=2)


class Gratuity(Params):
    provision_rate: Rate
    eligibility_years: Decimal = Field(ge=0, le=50, max_digits=4, decimal_places=2)
    fixed_term_eligibility_years: Decimal = Field(ge=0, le=50, max_digits=4, decimal_places=2)
    days_per_year: Decimal = Field(gt=0, le=60, max_digits=4, decimal_places=1)
    divisor_days: Decimal = Field(gt=0, le=31, max_digits=4, decimal_places=1)
    maximum_amount: Money


class WageDefinition(Params):
    # When excluded components exceed this share of remuneration, the excess is added back to wages.
    exclusion_threshold_percent: Rate


class MinimumWage(Params):
    zone: str = Field(default="", max_length=60)
    industry: str = Field(default="", max_length=120)
    skill_category: Literal["unskilled", "semi_skilled", "skilled", "highly_skilled"]
    daily_rate: Money
    monthly_rate: Decimal | None = Field(default=None, ge=0, le=999999999, max_digits=12, decimal_places=2)


class TaxSlab(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upto: Decimal | None = Field(default=None, ge=0, le=9999999999, max_digits=13, decimal_places=2)
    rate: Rate


class TDS(Params):
    regime: Literal["new", "old"]
    standard_deduction: Money
    rebate_income_limit: Money
    rebate_maximum: Money
    cess_percent: Rate
    slabs: list[TaxSlab] = Field(min_length=1, max_length=20)
    surcharge: list[TaxSlab] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def ordered(self):
        limits = [slab.upto for slab in self.slabs]
        if limits[-1] is not None or any(limit is None for limit in limits[:-1]) or limits[:-1] != sorted(limits[:-1]):
            raise ValueError("Tax slabs must be in increasing order and end with an open top slab")
        return self


class Bonus(Params):
    minimum_percent: Rate
    maximum_percent: Rate
    eligibility_wage_ceiling: Money
    calculation_ceiling: Money


class Overtime(Params):
    rate_multiplier: Decimal = Field(gt=0, le=10, max_digits=4, decimal_places=2)
    hours_per_day: Decimal = Field(gt=0, le=24, max_digits=4, decimal_places=2)
    requires_approval: bool = True


class PayrollPolicy(Params):
    day_basis: Literal["calendar", "working", "fixed"] = "calendar"
    fixed_days: int = Field(default=30, ge=20, le=31)
    lop_method: Literal["gross", "component", "basic"] = "gross"
    rounding: Literal["rupee", "half", "none"] = "rupee"


TYPES = {
    "PF": (PF, "Provident fund, EPS and EDLI", False),
    "ESI": (ESI, "Employees' State Insurance", False),
    "PT": (PT, "Professional tax (per state)", True),
    "LWF": (LWF, "Labour welfare fund (per state)", True),
    "GRATUITY": (Gratuity, "Gratuity provision and eligibility", False),
    "WAGE_DEFINITION": (WageDefinition, "Labour Code wage definition (50% rule)", False),
    "MIN_WAGE": (MinimumWage, "Minimum wage (per state and category)", True),
    "TDS": (TDS, "Income-tax slabs by tax year and regime", False),
    "BONUS": (Bonus, "Statutory bonus", False),
    "OVERTIME": (Overtime, "Overtime rate", False),
    "PAYROLL_POLICY": (PayrollPolicy, "Company payroll policy (days, LOP, rounding)", False),
}
RuleType = Literal["PF", "ESI", "PT", "LWF", "GRATUITY", "WAGE_DEFINITION", "MIN_WAGE", "TDS", "BONUS", "OVERTIME", "PAYROLL_POLICY"]


def validated_params(rule_type, params):
    return TYPES[rule_type][0].model_validate(params).model_dump(mode="json")


def rule_key(rule_type, state=None, employee_category=None, params=None):
    parts = [rule_type]
    if state:
        parts.append(state.strip().upper())
    if rule_type == "TDS":
        parts.append((params or {}).get("regime", "").upper())
    if rule_type == "MIN_WAGE":
        parts += [str((params or {}).get(key, "")).strip().upper() for key in ("zone", "industry", "skill_category")]
    if employee_category:
        parts.append(employee_category.strip().upper())
    return ":".join(part for part in parts if part)[:80]


def effective_rule(db, customer_id, rule_type, on: date, state=None, employee_category=None, regime=None):
    """Approved rule in force on `on`. State and category specific versions win over general ones."""
    query = select(StatutoryRule).where(
        StatutoryRule.customer_id == customer_id, StatutoryRule.rule_type == rule_type, StatutoryRule.status == "active",
        StatutoryRule.effective_from <= on, or_(StatutoryRule.effective_to.is_(None), StatutoryRule.effective_to >= on))
    candidates = [rule for rule in db.scalars(query)
                  if (rule.state is None or (state and rule.state.upper() == state.upper()))
                  and (rule.employee_category is None or (employee_category and rule.employee_category.upper() == employee_category.upper()))
                  and (regime is None or rule.params.get("regime") == regime)]
    if TYPES[rule_type][2] and state:
        candidates = [rule for rule in candidates if rule.state]
    candidates.sort(key=lambda rule: (rule.state is not None, rule.employee_category is not None, rule.effective_from), reverse=True)
    return candidates[0] if candidates else None


REVIEW = "Standard published value loaded by Hirava; review with your payroll/compliance professional before live payroll"
FY_START = date(2026, 4, 1)
DEFAULTS = [
    ("PF", "EPF, EPS and EDLI", None, FY_START, {
        "employee_rate": "12", "employer_rate": "12", "eps_rate": "8.33", "wage_ceiling": "15000", "eps_wage_ceiling": "15000",
        "edli_rate": "0.5", "edli_wage_ceiling": "15000", "admin_charge_rate": "0.5", "rounding": "nearest"}, "EPFO contribution rates"),
    ("ESI", "ESI contributions", None, FY_START, {
        "employee_rate": "0.75", "employer_rate": "3.25", "eligibility_ceiling": "21000", "period_start_months": [4, 10]}, "ESIC contribution rates"),
    ("PT", "Telangana professional tax", "Telangana", FY_START, {"frequency": "monthly", "slabs": [
        {"min": "0", "max": "15000", "amount": "0"}, {"min": "15000.01", "max": "20000", "amount": "150"},
        {"min": "20000.01", "amount": "200"}]}, "Telangana Tax on Professions, Trades, Callings and Employments Act"),
    ("PT", "Maharashtra professional tax", "Maharashtra", FY_START, {"frequency": "monthly", "annual_maximum": "2500", "slabs": [
        {"min": "0", "max": "7500", "amount": "0", "gender": "male"},
        {"min": "7500.01", "max": "10000", "amount": "175", "gender": "male"},
        {"min": "10000.01", "amount": "200", "gender": "male", "month_amounts": {"2": "300"}},
        {"min": "0", "max": "25000", "amount": "0", "gender": "female"},
        {"min": "25000.01", "amount": "200", "gender": "female", "month_amounts": {"2": "300"}}]}, "Maharashtra State Tax on Professions Act"),
    ("LWF", "Telangana labour welfare fund", "Telangana", FY_START, {
        "employee_amount": "2", "employer_amount": "5", "deduction_months": [12]}, "Telangana Labour Welfare Fund Act"),
    ("LWF", "Maharashtra labour welfare fund", "Maharashtra", FY_START, {
        "employee_amount": "25", "employer_amount": "75", "deduction_months": [6, 12]}, "Maharashtra Labour Welfare Fund Act"),
    ("GRATUITY", "Gratuity", None, date(2025, 11, 21), {
        "provision_rate": "4.81", "eligibility_years": "5", "fixed_term_eligibility_years": "1", "days_per_year": "15",
        "divisor_days": "26", "maximum_amount": "2000000"}, "Code on Social Security, 2020"),
    ("WAGE_DEFINITION", "Labour Code wage definition", None, date(2025, 11, 21), {
        "exclusion_threshold_percent": "50"}, "Labour Codes wage definition, Ministry of Labour FAQ"),
    ("TDS", "Income tax - new regime", None, FY_START, {
        "regime": "new", "standard_deduction": "75000", "rebate_income_limit": "1200000", "rebate_maximum": "60000", "cess_percent": "4",
        "slabs": [{"upto": "400000", "rate": "0"}, {"upto": "800000", "rate": "5"}, {"upto": "1200000", "rate": "10"},
                  {"upto": "1600000", "rate": "15"}, {"upto": "2000000", "rate": "20"}, {"upto": "2400000", "rate": "25"}, {"rate": "30"}],
        "surcharge": [{"upto": "5000000", "rate": "0"}, {"upto": "10000000", "rate": "10"}, {"upto": "20000000", "rate": "15"}, {"rate": "25"}]},
     "Income-tax Act, 2025 - tax year 2026-27"),
    ("TDS", "Income tax - old regime", None, FY_START, {
        "regime": "old", "standard_deduction": "50000", "rebate_income_limit": "500000", "rebate_maximum": "12500", "cess_percent": "4",
        "slabs": [{"upto": "250000", "rate": "0"}, {"upto": "500000", "rate": "5"}, {"upto": "1000000", "rate": "20"}, {"rate": "30"}],
        "surcharge": [{"upto": "5000000", "rate": "0"}, {"upto": "10000000", "rate": "10"}, {"upto": "20000000", "rate": "15"},
                      {"upto": "50000000", "rate": "25"}, {"rate": "37"}]}, "Income-tax Act, 2025 - tax year 2026-27"),
    ("BONUS", "Statutory bonus", None, FY_START, {
        "minimum_percent": "8.33", "maximum_percent": "20", "eligibility_wage_ceiling": "21000", "calculation_ceiling": "7000"},
     "Code on Wages - bonus"),
    ("OVERTIME", "Overtime", None, FY_START, {"rate_multiplier": "2", "hours_per_day": "8", "requires_approval": True}, "Code on Wages - overtime"),
    ("PAYROLL_POLICY", "Company payroll policy", None, FY_START, {
        "day_basis": "calendar", "fixed_days": 30, "lop_method": "gross", "rounding": "rupee"}, "Company policy (default)"),
]
