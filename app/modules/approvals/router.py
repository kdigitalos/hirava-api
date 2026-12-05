"""Approval rules settings: administrators choose who approves each workflow; HR can read them."""
from fastapi import Depends, HTTPException, Request
from pydantic import Field

from app.core.compatibility_routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit
from app.data.database import get_db, utcnow
from app.modules.approvals.models import ApprovalSettings
from app.modules.approvals.service import Rules, rules, stored

router = APIRouter(prefix="/api/approval-settings", tags=["Approval rules"])


class SettingsInput(Input):
    rules: Rules
    expected_version: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=3, max_length=1000)


def payload(db, customer_id):
    row = stored(db, customer_id)
    return {"rules": rules(db, customer_id).model_dump(), "version": row.version if row else None,
            "updated_at": row.updated_at if row else None}


@router.get("")
def get_settings(user=Depends(require("hr", "manager", "employee", "finance", "payroll_manager", module="hrms")), db=Depends(get_db)):
    return payload(db, user.customer_id)


@router.put("")
def save_settings(body: SettingsInput, request: Request, user=Depends(require(module="hrms")), db=Depends(get_db)):
    row = stored(db, user.customer_id, lock=True)
    if row is not None and body.expected_version != row.version:
        raise HTTPException(409, "Approval rules changed; reload before saving")
    before = rules(db, user.customer_id).model_dump()
    if row is None:
        row = ApprovalSettings(customer_id=user.customer_id)
        db.add(row)
    row.settings, row.updated_by, row.updated_at = body.rules.model_dump(), user.id, utcnow()
    db.flush()
    after = body.rules.model_dump()
    changes = {f"{section}.{key}": {"old": before[section][key], "new": value}
               for section, values in after.items() for key, value in values.items() if before[section][key] != value}
    audit(db, user, "approval_rules.saved", row, request, reason=body.reason, changes=changes)
    return payload(db, user.customer_id)
