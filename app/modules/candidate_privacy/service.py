"""Removing candidates' personal data while keeping anonymous pipeline records for reporting.

Hired candidates are never erased (their data now belongs to the employee record). Candidates in a talent
pool are kept by automatic retention but can still be erased on their own request."""
import logging
import re
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, update

from app.modules.candidate_privacy.models import CandidateErasure, RetentionSettings

ANONYMIZED = "anonymized"
RESUME = re.compile(r"^/api/v1/careers/resumes/([0-9a-f]{32})$")


def settings_row(db, customer_id, lock=False):
    query = select(RetentionSettings).where(RetentionSettings.customer_id == customer_id)
    return db.scalar(query.with_for_update() if lock else query)


def current_settings(db, customer_id):
    row = settings_row(db, customer_id)
    return {"retention_days": row.retention_days if row else 180, "statuses": row.statuses if row else ["Rejected", "Withdrawn"],
            "automatic": row.automatic if row else False, "version": row.version if row else None,
            "updated_at": row.updated_at if row else None}


def is_anonymized(profile):
    return isinstance(profile, list) and any(isinstance(item, dict) and item.get("name") == ANONYMIZED for item in profile)


def protected(db, customer_id, candidate_ids):
    """Candidates that automatic retention keeps: hired, offered or in a talent pool."""
    from app.agents.models import TalentPoolMember
    from app.modules.rms_offers.models import CandidateOffer
    ids = list(candidate_ids)
    if not ids:
        return set()
    hired = set(db.scalars(select(CandidateOffer.candidate_id).where(CandidateOffer.customer_id == customer_id, CandidateOffer.candidate_id.in_(ids),
                                                                     CandidateOffer.status.in_(("accepted", "hired")))))
    pooled = set(db.scalars(select(TalentPoolMember.candidate_id).where(TalentPoolMember.candidate_id.in_(ids))))
    return hired | pooled


def eligible(db, customer_id, now=None):
    """Unsuccessful candidates whose last update is older than the retention period."""
    from app.modules.recruiting.public_intake import pipeline_table
    settings = current_settings(db, customer_id)
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=settings["retention_days"])
    table = pipeline_table(db)
    rows = db.execute(select(table.c.id, table.c.job_opening_id, table.c.object, table.c.status, table.c.updated_at)
                      .where(table.c.status.in_(settings["statuses"]), table.c.updated_at < cutoff.replace(tzinfo=None))).all()
    rows = [row for row in rows if not is_anonymized(row[2])]
    keep = protected(db, customer_id, [row[0] for row in rows])
    return [{"id": row[0], "job_alias": row[1], "status": row[3], "updated_at": row[4]} for row in rows if row[0] not in keep]


def erase(db, settings, actor_id, candidate_id, kind, reason):
    """Remove one candidate's personal data everywhere Hirava stores it."""
    from app.agents.models import CandidateLink, InterviewPanelFeedback, ScreeningJob, TalentPoolMember, VoiceInterview
    from app.data.imported import has_table, table as imported_table
    from app.modules.recruiting.public_intake import pipeline_table
    from app.modules.rms_offers.models import ApplicationStatusLink, CandidateOffer
    customer_id = settings.customer_id
    table = pipeline_table(db)
    row = db.execute(select(table).where(table.c.id == candidate_id).with_for_update()).mappings().first()
    if row is None:
        raise HTTPException(404, "Candidate not found")
    if is_anonymized(row["object"]):
        raise HTTPException(409, "This candidate's data was already removed")
    if row["status"] == "Hired" or db.scalar(select(CandidateOffer.id).where(CandidateOffer.customer_id == customer_id,
                                                                            CandidateOffer.candidate_id == candidate_id, CandidateOffer.status == "hired")):
        raise HTTPException(409, "Hired candidates are employees now; their data is kept in the employee record")
    resume_keys = [f"resumes/{match.group(1)}.pdf" for item in row["object"] or [] if isinstance(item, dict)
                   for match in [RESUME.match(str(item.get("value") or ""))] if match]
    now = datetime.now(timezone.utc)
    profile = [{"name": "firstName", "label": "First name", "value": "Removed", "type": "text"},
               {"name": "lastName", "label": "Last name", "value": "candidate", "type": "text"},
               {"name": ANONYMIZED, "label": "Personal data removed", "value": now.isoformat(), "type": "text"}]
    db.execute(update(table).where(table.c.id == candidate_id).values(object=profile, questions=[]))
    db.execute(update(ScreeningJob).where(ScreeningJob.customer_id == customer_id, ScreeningJob.candidate_id == candidate_id)
               .values(rubric={}, result=None, error=None))
    db.execute(update(VoiceInterview).where(VoiceInterview.customer_id == customer_id, VoiceInterview.candidate_id == candidate_id)
               .values(answers=[], realtime_transcript=[], summary=None, current_question=""))
    db.execute(update(InterviewPanelFeedback).where(InterviewPanelFeedback.customer_id == customer_id, InterviewPanelFeedback.candidate_id == candidate_id)
               .values(notes=None))
    db.execute(delete(CandidateLink).where(CandidateLink.customer_id == customer_id, or_(CandidateLink.left_id == candidate_id, CandidateLink.right_id == candidate_id)))
    db.execute(delete(ApplicationStatusLink).where(ApplicationStatusLink.customer_id == customer_id, ApplicationStatusLink.candidate_id == candidate_id))
    db.execute(delete(TalentPoolMember).where(TalentPoolMember.candidate_id == candidate_id))
    db.execute(update(CandidateOffer).where(CandidateOffer.customer_id == customer_id, CandidateOffer.candidate_id == candidate_id)
               .values(response=None, link_hash=None, terms=None))
    for model, values in (("RmsInterview", {"candidateName": "Removed candidate", "email": None}), ("RmsInterviewSchedule", {"email": None}),
                          ("RmsFeedback", {"description": None})):
        legacy = imported_table(db, model)
        if has_table(db, legacy):
            db.execute(update(legacy).where(legacy.c.candidateId == candidate_id).values(**values))
    # The résumé repository keeps a searchable copy (text, contact details) under the same file receipt.
    from app.modules.resume_library.models import ResumeDocument
    receipts = [key.split("/")[-1].removesuffix(".pdf") for key in resume_keys]
    db.execute(delete(ResumeDocument).where(ResumeDocument.customer_id == customer_id,
        or_(ResumeDocument.candidate_id == candidate_id, ResumeDocument.receipt.in_(receipts or [""]))))
    deleted = False
    for key in resume_keys:
        try:
            from app.core import object_storage
            object_storage.delete(settings, key)
            deleted = True
        except HTTPException:
            logging.getLogger(__name__).warning("Resume file could not be deleted during candidate erasure; retry from the register")
    db.add(CandidateErasure(customer_id=customer_id, candidate_id=candidate_id, job_alias=row["job_opening_id"], kind=kind,
                            reason=reason, erased_by=actor_id, erased_at=now, resume_deleted=deleted or not resume_keys))
    return {"candidate_id": candidate_id, "resume_deleted": deleted or not resume_keys}


def run_retention(db, settings, actor_id=None, now=None):
    erased = [erase(db, settings, actor_id, row["id"], "retention", f"Retention period ended ({row['status']})") for row in eligible(db, settings.customer_id, now)]
    return len(erased)


def apply_scheduled(sessions, settings):
    """Daily run, only when automatic retention is switched on."""
    with sessions.begin() as db:
        if not current_settings(db, settings.customer_id)["automatic"]:
            return 0
        return run_retention(db, settings)
