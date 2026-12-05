"""Approval rules with defaults that match how Hirava behaved before they became configurable."""
from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.modules.approvals.models import ApprovalSettings


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeaveRules(Strict):
    # manager_or_hr: either approves. manager_then_hr: the manager approves first, then HR (only above
    # hr_review_above_days working days when set). hr_only: managers cannot approve leave.
    mode: Literal["manager_or_hr", "manager_then_hr", "hr_only"] = "manager_or_hr"
    hr_review_above_days: int = Field(default=0, ge=0, le=60)


class ClaimRules(Strict):
    # The reporting manager reviews claims always, only above an amount, or never; Finance always reviews after.
    manager_step: Literal["always", "above_amount", "never"] = "always"
    manager_threshold: int = Field(default=0, ge=0, le=10_000_000)


class CorrectionRules(Strict):
    approver: Literal["manager_or_hr", "hr_only"] = "manager_or_hr"


class OvertimeRules(Strict):
    approver: Literal["manager_or_hr", "hr_only"] = "manager_or_hr"


class ExitRules(Strict):
    manager_acceptance: bool = True


class JobChangeRules(Strict):
    managers_can_raise: bool = True


class Rules(Strict):
    leave: LeaveRules = LeaveRules()
    claims: ClaimRules = ClaimRules()
    attendance_corrections: CorrectionRules = CorrectionRules()
    overtime: OvertimeRules = OvertimeRules()
    exits: ExitRules = ExitRules()
    job_changes: JobChangeRules = JobChangeRules()


def stored(db, customer_id, lock=False):
    query = select(ApprovalSettings).where(ApprovalSettings.customer_id == customer_id)
    return db.scalar(query.with_for_update() if lock else query)


def rules(db, customer_id) -> Rules:
    """Current rules; any value not saved yet keeps its default."""
    row = stored(db, customer_id)
    merged = Rules().model_dump()
    for section, values in ((row.settings if row else None) or {}).items():
        if section in merged and isinstance(values, dict):
            merged[section].update({key: value for key, value in values.items() if key in merged[section]})
    return Rules.model_validate(deepcopy(merged))
