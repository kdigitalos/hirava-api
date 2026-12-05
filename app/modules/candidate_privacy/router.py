"""Candidate data retention settings, preview, manual run, erasure on request and the erasure register."""
from typing import Literal

from fastapi import Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import select

from app.core.compatibility_routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, view
from app.data.database import get_db, utcnow
from app.modules.candidate_privacy.models import CandidateErasure, RetentionSettings
from app.modules.candidate_privacy.service import current_settings, eligible, erase, run_retention, settings_row

router = APIRouter(prefix="/api/v1/rms/data-retention", tags=["Candidate data retention"])
viewers = require("hr", "recruiter", module="rms")
admin = require(module="rms")


class SettingsInput(Input):
    retention_days: int = Field(ge=30, le=3650)
    statuses: list[Literal["Rejected", "Withdrawn", "Unassessed"]] = Field(min_length=1, max_length=3)
    automatic: bool
    expected_version: int | None = Field(default=None, ge=1)


class ErasureInput(Input):
    reason: str = Field(min_length=5, max_length=1000)


@router.get("")
def overview(user=Depends(viewers), db=Depends(get_db)):
    pending = eligible(db, user.customer_id)
    register = db.scalars(select(CandidateErasure).where(CandidateErasure.customer_id == user.customer_id)
                          .order_by(CandidateErasure.erased_at.desc()).limit(100)).all()
    return {"settings": current_settings(db, user.customer_id), "eligible": pending, "register": [view(row) for row in register]}


@router.put("/settings")
def save_settings(body: SettingsInput, request: Request, user=Depends(admin), db=Depends(get_db)):
    row = settings_row(db, user.customer_id, lock=True)
    if row is not None and body.expected_version != row.version:
        raise HTTPException(409, "Retention settings changed; reload before saving")
    if row is None:
        row = RetentionSettings(customer_id=user.customer_id)
        db.add(row)
    row.retention_days, row.statuses, row.automatic = body.retention_days, list(dict.fromkeys(body.statuses)), body.automatic
    row.updated_by, row.updated_at = user.id, utcnow()
    db.flush()
    audit(db, user, "candidate_retention.settings_saved", row, request, retention_days=row.retention_days, statuses=row.statuses, automatic=row.automatic)
    return current_settings(db, user.customer_id)


@router.post("/run")
def run_now(request: Request, user=Depends(admin), db=Depends(get_db)):
    count = run_retention(db, request.app.state.settings, user.id)
    db.flush()
    audit(db, user, "candidate_retention.run", user, request, erased=count)
    return {"erased": count}


@router.post("/candidates/{candidate_id}/erase")
def erase_on_request(candidate_id: int, body: ErasureInput, request: Request, user=Depends(require("hr", module="rms")), db=Depends(get_db)):
    """Right to erasure: remove one candidate's personal data when they ask."""
    result = erase(db, request.app.state.settings, user.id, candidate_id, "request", body.reason)
    db.flush()
    audit(db, user, "candidate.erased", user, request, candidate_id=candidate_id)
    return result
