from app.core.access import account_roles, has_role
from app.core.routing import APIRouter
from fastapi import Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from sqlalchemy import or_, select
from app.core.models import AuditEvent, User
from app.core.schemas import Decision
from app.core.security import require
from app.core.service import audit, find, rows, state_is, view
from app.data.database import get_db, utcnow
from app.modules.organization.models import OrganizationUnit, Position
from app.modules.recruiting.models import Application, Candidate, JobReference, Requisition
from app.modules.recruiting.schemas import (ApplicationCreate, ApplicationQuestionsUpdate, InterviewRoundsUpdate, ApplicationTransition, CandidateCreate,
                                            RequisitionCreate, RequisitionUpdate)

router = APIRouter(prefix="/rms", tags=["recruiting"])
recruiter = require("recruiter", module="rms")


def hiring_manager_only(user):
    """Managers without recruiting or HR responsibilities see and manage only their own job requests."""
    return not has_role(user, "recruiter", "hr", "admin")


@router.get("/recruiters")
def recruiter_options(user=Depends(require("recruiter", "hr", "manager", module="rms")), db: Session = Depends(get_db)):
    return [{"id": row.id, "name": row.name} for row in db.scalars(select(User).where(
        User.customer_id == user.customer_id, User.active.is_(True))).all() if not account_roles(row).isdisjoint({"recruiter", "admin"})]


@router.get("/job-aliases/{legacy_id}")
def resolve_job_alias(legacy_id: int, user=Depends(require("recruiter", "hr", "manager", module="rms")), db: Session = Depends(get_db)):
    ref = db.get(JobReference, legacy_id)
    if ref is None:
        raise HTTPException(404, "Record not found")
    return job_view(db, scoped_requisition(db, ref.requisition_id, user))


def job_view(db, record):
    result = view(record)
    result['legacy_id'] = db.scalar(select(JobReference.id).where(JobReference.requisition_id == record.id))
    return result


def validate_job_details(db, details, position, user):
    if details.no_of_openings > position.capacity:
        raise HTTPException(422, "Openings exceed the linked position capacity")
    if details.recruiter_id:
        assigned = find(db, User, details.recruiter_id, user.customer_id)
        if not assigned.active or account_roles(assigned).isdisjoint({"recruiter", "admin"}):
            raise HTTPException(422, "Assigned recruiter must be an active recruiter or administrator")


def scoped_requisition(db, record_id, user, *, lock=False):
    record = find(db, Requisition, record_id, user.customer_id, lock=lock)
    if hiring_manager_only(user) and record.requested_by != user.id:
        raise HTTPException(404, "Record not found")
    return record


@router.post("/requisitions", status_code=201)
def create_requisition(body: RequisitionCreate, request: Request,
                       user=Depends(require("recruiter", "manager", module="rms")), db: Session = Depends(get_db)):
    if body.position_id:
        position = find(db, Position, body.position_id, user.customer_id, lock=True)
    else:
        # A job-specific headcount record removes the separate setup step. The
        # requisition still needs a different HR/admin approver before publishing.
        department = body.job_details.department[:200] or "Recruitment"
        unit = db.scalar(select(OrganizationUnit).where(
            OrganizationUnit.customer_id == user.customer_id,
            OrganizationUnit.kind == "department", OrganizationUnit.name == department).order_by(OrganizationUnit.id))
        if unit is None:
            unit = OrganizationUnit(customer_id=user.customer_id, name=department, kind="department")
            db.add(unit)
            audit(db, user, "organization_unit.created_from_job", unit, request)
        position = Position(customer_id=user.customer_id, title=body.title, unit_id=unit.id,
                            capacity=body.job_details.no_of_openings,
                            manager_id=user.id if hiring_manager_only(user) else None)
        db.add(position)
        audit(db, user, "position.created_from_job", position, request)
    if hiring_manager_only(user) and position.manager_id != user.id:
        raise HTTPException(403, "Managers can request only their own positions")
    validate_job_details(db, body.job_details, position, user)
    record = Requisition(customer_id=user.customer_id, requested_by=user.id,
                         **{**body.model_dump(mode="json"), "position_id": position.id})
    db.add(record)
    audit(db, user, "requisition.created", record, request, managed_position=body.position_id is None)
    db.add(JobReference(requisition_id=record.id))
    db.flush()
    return job_view(db, record)


@router.get("/requisitions")
def list_requisitions(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                      search: str = Query("", max_length=200), status: str | None = Query(None, max_length=30),
                      user=Depends(require("recruiter", "hr", "manager", module="rms")), db: Session = Depends(get_db)):
    conditions = [Requisition.requested_by == user.id] if hiring_manager_only(user) else []
    if search.strip():
        conditions.append(or_(Requisition.title.icontains(search.strip(), autoescape=True),
                              Requisition.description.icontains(search.strip(), autoescape=True)))
    if status:
        conditions.append(Requisition.status == status)
    return [job_view(db, row) for row in rows(db, Requisition, user.customer_id, offset, limit, *conditions)]


@router.get("/requisitions/{record_id}")
def get_requisition(record_id: str, user=Depends(require("recruiter", "hr", "manager", module="rms")),
                    db: Session = Depends(get_db)):
    return job_view(db, scoped_requisition(db, record_id, user))


@router.patch("/requisitions/{record_id}")
def edit_requisition(record_id: str, body: RequisitionUpdate, request: Request,
                     user=Depends(require("recruiter", "manager", module="rms")), db: Session = Depends(get_db)):
    record = scoped_requisition(db, record_id, user, lock=True)
    state_is(record, "draft")
    if record.version != body.expected_version:
        raise HTTPException(409, "Record changed; reload before editing")
    changes = body.model_dump(mode="json", exclude_unset=True, exclude={"expected_version"})
    if body.job_details is not None:
        position = find(db, Position, record.position_id, user.customer_id, lock=True)
        # Only positions created for this job can be resized here. Old/shared
        # organization headcount retains its original capacity boundary.
        created = db.scalar(select(AuditEvent).where(
            AuditEvent.customer_id == user.customer_id, AuditEvent.resource_type == "requisitions",
            AuditEvent.resource_id == record.id, AuditEvent.action == "requisition.created"))
        managed = created is not None and created.details.get("managed_position") is True
        if managed and body.job_details.no_of_openings != position.capacity:
            other = db.scalar(select(Requisition.id).where(
                Requisition.position_id == position.id, Requisition.id != record.id).limit(1))
            if other or position.occupied:
                raise HTTPException(409, "This position is already in use. HR must review its headcount before it changes.")
            position.capacity = body.job_details.no_of_openings
            audit(db, user, "position.resized_from_job", position, request, capacity=position.capacity)
        validate_job_details(db, body.job_details, position, user)
        # Whole-object replacement is explicit; omitted details leave them intact.
        changes['job_details'] = body.job_details.model_dump(mode="json")
    for field, value in changes.items():
        setattr(record, field, value)
    audit(db, user, "requisition.updated", record, request, fields=sorted(changes))
    return job_view(db, record)


@router.put("/requisitions/{record_id}/application-questions")
def save_application_questions(record_id: str, body: ApplicationQuestionsUpdate, request: Request,
                               user=Depends(require("recruiter", "hr", module="rms")), db: Session = Depends(get_db)):
    """Questions can change at any stage before closing; submitted answers keep the wording they answered."""
    record = scoped_requisition(db, record_id, user, lock=True)
    state_is(record, "draft", "submitted", "approved", "published")
    if record.version != body.expected_version:
        raise HTTPException(409, "This job changed; reload before editing its questions")
    questions = [question.model_dump(mode="json") for question in body.questions]
    details = {**(record.job_details or {}), "application_questions": questions}
    if body.standard_fields is not None:
        details["standard_fields"] = {key: setting.model_dump(mode="json") for key, setting in body.standard_fields.items()}
    record.job_details = details
    audit(db, user, "requisition.application_questions_updated", record, request, count=len(questions),
          hidden=sorted(k for k, v in (body.standard_fields or {}).items() if not v.show),
          required=sorted(k for k, v in (body.standard_fields or {}).items() if v.required))
    db.flush()
    return job_view(db, record)


@router.put("/requisitions/{record_id}/interview-rounds")
def save_interview_rounds(record_id: str, body: InterviewRoundsUpdate, request: Request,
                          user=Depends(require("recruiter", "hr", module="rms")), db: Session = Depends(get_db)):
    """Rounds can change until the job closes, but never below a round a candidate has already reached."""
    record = scoped_requisition(db, record_id, user, lock=True)
    state_is(record, "draft", "submitted", "approved", "published")
    if record.version != body.expected_version:
        raise HTTPException(409, "This job changed; reload before editing its interview rounds")
    from app.modules.recruiting.pipeline_interviews import highest_level_used
    used = highest_level_used(db, user, record.id)
    if len(body.rounds) < used:
        raise HTTPException(409, f"Candidates have already reached round L{used}. Keep at least {used} rounds.")
    rounds = [item.model_dump(mode="json") for item in body.rounds]
    record.job_details = {**(record.job_details or {}), "interview_rounds": rounds}
    audit(db, user, "requisition.interview_rounds_updated", record, request, count=len(rounds))
    db.flush()
    return job_view(db, record)


@router.post("/requisitions/{record_id}/submit")
def submit_requisition(record_id: str, request: Request, user=Depends(require("recruiter", "manager", module="rms")),
                       db: Session = Depends(get_db)):
    record = find(db, Requisition, record_id, user.customer_id, lock=True)
    if hiring_manager_only(user) and record.requested_by != user.id:
        raise HTTPException(404, "Record not found")
    state_is(record, "draft")
    record.status = "submitted"
    audit(db, user, "requisition.submitted", record, request)
    # Approvers learn there is a job waiting for them, as they do for leave and claims.
    from app.core.notifications import notify_reviewers
    notify_reviewers(db, user, f"Job opening '{record.title}' is waiting for your approval.", "/RMS/job-openings")
    return view(record)


@router.post("/requisitions/{record_id}/approve")
def approve_requisition(record_id: str, body: Decision, request: Request,
                        user=Depends(require("hr", module="rms")), db: Session = Depends(get_db)):
    record = find(db, Requisition, record_id, user.customer_id, lock=True)
    state_is(record, "submitted")
    # Administrators may approve their own requests; every other requester needs a different approver.
    self_approved = record.requested_by == user.id
    if self_approved and not has_role(user, "admin"):
        raise HTTPException(403, "A different approver must approve the requisition")
    record.status, record.approved_by = "approved", user.id
    audit(db, user, "requisition.approved", record, request, reason=body.reason, self_approved=self_approved)
    if not self_approved:
        from app.core.notifications import deliver
        deliver(db, user, record.requested_by, f"Job opening '{record.title}' was approved and can be published.", "/RMS/job-openings")
    return view(record)


@router.post("/requisitions/{record_id}/publish")
def publish_requisition(record_id: str, request: Request, user=Depends(recruiter), db: Session = Depends(get_db)):
    record = find(db, Requisition, record_id, user.customer_id, lock=True)
    state_is(record, "approved")
    record.status = "published"
    audit(db, user, "requisition.published", record, request)
    from app.agents.job_matching import recommendations
    matches = recommendations(db, record)
    audit(db, user, "requisition.candidates_matched", record, request,
          matched_count=matches["matching_candidates"], method=matches["method"])
    return {**view(record), "candidate_recommendations": matches}


@router.get("/requisitions/{record_id}/recommendations")
def candidate_recommendations(record_id: str, user=Depends(require("recruiter", "hr", module="rms")),
                              db: Session = Depends(get_db)):
    record = scoped_requisition(db, record_id, user)
    state_is(record, "draft", "submitted", "approved", "published")
    from app.agents.job_matching import recommendations
    # Recomputed on read: edited requirements, profiles and deleted candidates never
    # leave a stale persisted recommendation on the job.
    return recommendations(db, record)


@router.post("/requisitions/{record_id}/close")
def close_requisition(record_id: str, body: Decision, request: Request, user=Depends(recruiter), db: Session = Depends(get_db)):
    record = find(db, Requisition, record_id, user.customer_id, lock=True)
    state_is(record, "approved", "published")
    record.status = "closed"
    audit(db, user, "requisition.closed", record, request, reason=body.reason)
    return view(record)


@router.post("/candidates", status_code=201)
def create_candidate(body: CandidateCreate, request: Request, user=Depends(recruiter), db: Session = Depends(get_db)):
    record = Candidate(customer_id=user.customer_id, name=body.name, email=str(body.email).lower(),
                       consent_at=utcnow(), consent_notice=body.consent_notice)
    db.add(record)
    audit(db, user, "candidate.created", record, request)
    return view(record)


@router.get("/candidates")
def candidates(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
               user=Depends(recruiter), db: Session = Depends(get_db)):
    return [view(row) for row in rows(db, Candidate, user.customer_id, offset, limit)]


@router.post("/applications", status_code=201)
def create_application(body: ApplicationCreate, request: Request, user=Depends(recruiter), db: Session = Depends(get_db)):
    find(db, Candidate, body.candidate_id, user.customer_id)
    requisition = find(db, Requisition, body.requisition_id, user.customer_id, lock=True)
    state_is(requisition, "published")
    record = Application(customer_id=user.customer_id, **body.model_dump())
    db.add(record)
    audit(db, user, "application.created", record, request)
    return view(record)


@router.get("/applications")
def applications(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                 user=Depends(recruiter), db: Session = Depends(get_db)):
    return [view(row) for row in rows(db, Application, user.customer_id, offset, limit)]


@router.post("/applications/{record_id}/transition")
def transition_application(record_id: str, body: ApplicationTransition, request: Request,
                           user=Depends(recruiter), db: Session = Depends(get_db)):
    record = find(db, Application, record_id, user.customer_id, lock=True)
    allowed = {"applied": {"screening", "rejected", "withdrawn"},
               "screening": {"interviewing", "rejected", "withdrawn"},
               "interviewing": {"selected", "rejected", "withdrawn"}}
    if body.status not in allowed.get(record.status, set()):
        raise HTTPException(409, "Invalid application transition")
    record.status, record.disposition_reason = body.status, body.reason
    audit(db, user, "application.transitioned", record, request, status=body.status)
    return view(record)
