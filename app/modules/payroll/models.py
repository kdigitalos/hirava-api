from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, JSON, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.data.database import Record


class SalaryStructure(Record):
    __tablename__ = "salary_structures"
    __table_args__ = (UniqueConstraint("customer_id", "code", "effective_from"),)
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(160))
    effective_from: Mapped[date] = mapped_column(Date)
    components: Mapped[list] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(String(1000))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class StatutoryRule(Record):
    """One version of a configurable statutory rule (PF, ESI, PT, LWF, gratuity, tax slabs...).

    Versions of the same rule share `rule_key`. Only approved versions are used by payroll, and approving a
    version closes the previous one the day before, so earlier periods keep the rule they were run with."""
    __tablename__ = "payroll_statutory_rules"
    __table_args__ = (UniqueConstraint("customer_id", "rule_key", "rule_version"),)
    rule_key: Mapped[str] = mapped_column(String(80), index=True)
    rule_type: Mapped[str] = mapped_column(String(30), index=True)
    name: Mapped[str] = mapped_column(String(160))
    state: Mapped[str | None] = mapped_column(String(60))
    employee_category: Mapped[str | None] = mapped_column(String(60))
    params: Mapped[dict] = mapped_column(JSON)
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    rule_version: Mapped[int] = mapped_column(Integer, default=1)
    # draft -> active (approved) -> inactive (superseded or withdrawn); rejected drafts stay for history.
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    source_reference: Mapped[str] = mapped_column(String(500))
    change_reason: Mapped[str] = mapped_column(String(1000))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    approved_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    self_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EmployeePayrollProfile(Record):
    """Payroll and statutory settings for one employee. PAN and bank numbers are never returned unmasked."""
    __tablename__ = "employee_payroll_profiles"
    __table_args__ = (UniqueConstraint("customer_id", "employee_id"),)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    employment_type: Mapped[str] = mapped_column(String(30), default="permanent")
    state: Mapped[str | None] = mapped_column(String(60))
    work_location: Mapped[str | None] = mapped_column(String(160))
    project: Mapped[str | None] = mapped_column(String(160))
    client: Mapped[str | None] = mapped_column(String(160))
    payroll_group: Mapped[str | None] = mapped_column(String(60))
    confirmation_date: Mapped[date | None] = mapped_column(Date)
    # Salary assignment: structure code plus the input its calculation method expects.
    structure_code: Mapped[str | None] = mapped_column(String(40))
    pay_basis: Mapped[str] = mapped_column(String(10), default="gross")
    pay_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    pf_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    pf_wage_mode: Mapped[str] = mapped_column(String(10), default="ceiling")
    eps_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    international_worker: Mapped[bool] = mapped_column(Boolean, default=False)
    esi_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    pt_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    pt_state: Mapped[str | None] = mapped_column(String(60))
    lwf_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    gratuity_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    tds_applicable: Mapped[bool] = mapped_column(Boolean, default=True)
    gender: Mapped[str | None] = mapped_column(String(10))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    pan: Mapped[str | None] = mapped_column(String(10))
    aadhaar_status: Mapped[str | None] = mapped_column(String(20))
    uan: Mapped[str | None] = mapped_column(String(12))
    esic_number: Mapped[str | None] = mapped_column(String(17))
    bank_name: Mapped[str | None] = mapped_column(String(120))
    bank_account: Mapped[str | None] = mapped_column(String(18))
    ifsc: Mapped[str | None] = mapped_column(String(11))
    account_holder: Mapped[str | None] = mapped_column(String(160))
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PayGroup(Record):
    """A named group of employees paid with one salary structure. One structure can serve many pay groups."""
    __tablename__ = "pay_groups"
    __table_args__ = (UniqueConstraint("customer_id", "code"),)
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(String(1000))
    structure_code: Mapped[str] = mapped_column(String(40), index=True)
    frequency: Mapped[str] = mapped_column(String(20), default="monthly")
    pay_day: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class PayGroupAssignment(Record):
    """One employee's membership of a pay group from start_date to end_date (inclusive; open when null).
    Memberships are end-dated, never deleted, so salary history stays auditable."""
    __tablename__ = "pay_group_assignments"
    pay_group_id: Mapped[str] = mapped_column(ForeignKey("pay_groups.id"), index=True)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    start_reason: Mapped[str] = mapped_column(String(1000))
    end_reason: Mapped[str | None] = mapped_column(String(1000))
    # How the membership started or ended: assigned / transferred_in, removed / transferred_out.
    start_kind: Mapped[str] = mapped_column(String(20), default="assigned")
    end_kind: Mapped[str | None] = mapped_column(String(20))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    ended_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PayrollRun(Record):
    """One month's payroll for all employees or one pay group.

    draft (calculated, editable) -> in_review (submitted) -> approved (by a second payroll manager) -> published
    (payslips visible to employees). A draft or a run in review can be cancelled; a rejected run goes back to draft."""
    __tablename__ = "payroll_runs"
    period: Mapped[date] = mapped_column(Date, index=True)  # first day of the month
    pay_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    scope_name: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    totals: Mapped[dict] = mapped_column(JSON, default=dict)
    note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    calculated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    self_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    published_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Payslip(Record):
    """One employee's pay in a run, with the inputs it was calculated from, so it can be explained later."""
    __tablename__ = "payslips"
    __table_args__ = (UniqueConstraint("run_id", "employee_id"),)
    run_id: Mapped[str] = mapped_column(ForeignKey("payroll_runs.id"), index=True)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    employee_code: Mapped[str | None] = mapped_column(String(60))
    employee_name: Mapped[str] = mapped_column(String(200))
    # ready: included in the run; excluded: cannot be paid yet (the reason says why) and is left out of the totals.
    status: Mapped[str] = mapped_column(String(20), default="ready")
    exclusion_reason: Mapped[str | None] = mapped_column(String(500))
    days_in_period: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=0)
    employed_days: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=0)
    lop_days_auto: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=0)
    lop_days_manual: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    paid_days: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=0)
    structure_code: Mapped[str | None] = mapped_column(String(40))
    structure_name: Mapped[str | None] = mapped_column(String(160))
    structure_effective_from: Mapped[date | None] = mapped_column(Date)
    tax_regime: Mapped[str | None] = mapped_column(String(3))
    lines: Mapped[list] = mapped_column(JSON, default=list)
    adjustments: Mapped[list] = mapped_column(JSON, default=list)
    full_gross: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    gross: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    deductions: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    reimbursements: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    employer_contributions: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    net_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    # Masked payment and identity details as they were when the run was calculated.
    payment: Mapped[dict] = mapped_column(JSON, default=dict)
    note: Mapped[str | None] = mapped_column(String(500))
