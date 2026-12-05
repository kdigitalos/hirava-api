"""Candidate interview self-scheduling.

A recruiter offers time slots for the candidate's next interview round. The candidate opens a private link,
sees only the slots every interviewer is still free for, and books one. Booking creates the interview through
the same path recruiters use, so double-booking protection and interviewer feedback tasks apply."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import select

from app.core.routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from app.modules.interview_booking.models import InterviewInvite
from app.modules.recruiting.pipeline_api import candidate as scoped_candidate, job as scoped_job
from app.modules.rms_offers.service import candidate_row, profile
from app.modules.workforce.attendance_time import IST

router = APIRouter(prefix="/rms/interview-invites", tags=["Interview self-scheduling"])
public = APIRouter(prefix="/careers/interview-booking", tags=["Interview self-scheduling (candidate)"])
read = require("hr", "recruiter", module="rms")
write = require("recruiter", module="rms")


class InviteInput(Input):
    candidate_id: int = Field(gt=0)
    interviewer_ids: list[str] = Field(min_length=1, max_length=10)
    slots: list[datetime] = Field(min_length=1, max_length=12)
    duration_minutes: int = Field(ge=15, le=240)
    meeting_platform: str = Field(default="Google Meet", min_length=2, max_length=100)
    interview_type: str = Field(default="Video", min_length=2, max_length=100)
    note: str = Field(default="", max_length=1000)
    expires_in_days: int = Field(default=5, ge=1, le=21)

    @model_validator(mode="after")
    def future_slots(self):
        if any(slot.tzinfo is None for slot in self.slots):
            raise ValueError("Slots must include a timezone")
        now = datetime.now(timezone.utc)
        if any(slot <= now + timedelta(hours=1) for slot in self.slots):
            raise ValueError("Offer slots at least an hour from now")
        if len({slot.astimezone(timezone.utc) for slot in self.slots}) != len(self.slots):
            raise ValueError("Each slot can be offered once")
        return self


class BookInput(Input):
    starts_at: datetime


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def interview_rows(db, candidate_id, job_alias):
    from app.modules.recruiting.pipeline_interviews import interview_table
    table = interview_table(db)
    return table, db.execute(select(table).where(table.c.jobId == job_alias, table.c.candidateId == candidate_id)).mappings().first()


def next_round(db, candidate_id, job_alias):
    from app.modules.recruiting.pipeline_interviews import STAGES
    _, parent = interview_rows(db, candidate_id, job_alias)
    if parent is None:
        return 1, None
    stage = next((key for key in STAGES if not parent[key]), None)
    if stage is None:
        raise HTTPException(409, "All interview rounds for this candidate are already scheduled")
    return int(stage[1:]), parent


def free(db, customer_id, interviewer_ids, starts_at, minutes):
    from app.agents.models import InterviewReservation
    ends_at = starts_at + timedelta(minutes=minutes)
    return db.scalar(select(InterviewReservation.id).where(InterviewReservation.customer_id == customer_id,
                     InterviewReservation.reviewer_id.in_(interviewer_ids), InterviewReservation.starts_at < ends_at,
                     InterviewReservation.ends_at > starts_at).limit(1)) is None


def invite_view(invite):
    data = view(invite)
    data.pop("link_hash", None)
    return data


@router.post("", status_code=201)
def create_invite(body: InviteInput, request: Request, user=Depends(write), db=Depends(get_db)):
    _, person = scoped_candidate(db, user, body.candidate_id, lock=True)
    scoped_job(db, user, person["job_opening_id"])
    if (person["status"] or "").strip() in ("Rejected", "Withdrawn", "Hired", "Offered"):
        raise HTTPException(409, "This candidate is not at an interview stage")
    level, _ = next_round(db, body.candidate_id, person["job_opening_id"])
    from app.core.models import User
    found = set(db.scalars(select(User.id).where(User.customer_id == user.customer_id, User.active.is_(True), User.id.in_(body.interviewer_ids))))
    if found != set(body.interviewer_ids):
        raise HTTPException(422, "Choose active interviewers")
    taken = [slot for slot in body.slots if not free(db, user.customer_id, body.interviewer_ids, slot, body.duration_minutes)]
    if taken:
        raise HTTPException(409, f"An interviewer is already busy at {taken[0].astimezone(IST):%d %b %I:%M %p} IST")
    if db.scalar(select(InterviewInvite.id).where(InterviewInvite.customer_id == user.customer_id, InterviewInvite.candidate_id == body.candidate_id,
                                                  InterviewInvite.status == "open")):
        raise HTTPException(409, "This candidate already has an open booking link; cancel it first")
    token = secrets.token_urlsafe(32)
    invite = InterviewInvite(customer_id=user.customer_id, candidate_id=body.candidate_id, job_alias=person["job_opening_id"],
                             duration_minutes=body.duration_minutes, interviewer_ids=list(dict.fromkeys(body.interviewer_ids)),
                             slots=sorted(slot.astimezone(timezone.utc).isoformat() for slot in body.slots), meeting_platform=body.meeting_platform,
                             interview_type=body.interview_type, note=body.note.strip() or None, link_hash=digest(token),
                             expires_at=utcnow() + timedelta(days=body.expires_in_days), status="open", created_by=user.id)
    db.add(invite)
    audit(db, user, "interview_invite.created", invite, request, candidate_id=body.candidate_id, round=level, slots=len(body.slots))
    db.flush()
    return {**invite_view(invite), "round": level, "booking_path": f"/book-interview#{token}"}


@router.get("")
def invites(candidate_id: int = Query(gt=0), user=Depends(read), db=Depends(get_db)):
    scoped_candidate(db, user, candidate_id)
    rows = db.scalars(select(InterviewInvite).where(InterviewInvite.customer_id == user.customer_id, InterviewInvite.candidate_id == candidate_id)
                      .order_by(InterviewInvite.created_at.desc())).all()
    now = utcnow()
    return [{**invite_view(row), "status": "expired" if row.status == "open" and aware(row.expires_at) < now else row.status} for row in rows]


@router.post("/{invite_id}/cancel")
def cancel(invite_id: str, request: Request, user=Depends(write), db=Depends(get_db)):
    invite = find(db, InterviewInvite, invite_id, user.customer_id, lock=True)
    if invite.status != "open":
        raise HTTPException(409, "Only an open booking link can be cancelled")
    invite.status = "cancelled"
    audit(db, user, "interview_invite.cancelled", invite, request)
    return invite_view(invite)


def by_token(db, request, token, lock=False):
    query = select(InterviewInvite).where(InterviewInvite.customer_id == request.app.state.settings.customer_id, InterviewInvite.link_hash == digest(token))
    invite = db.scalar(query.with_for_update() if lock else query)
    if invite is None:
        raise HTTPException(404, "This booking link is not valid")
    return invite


def public_view(db, invite):
    from app.modules.recruiting.models import JobReference, Requisition
    title = db.scalar(select(Requisition.title).join(JobReference, JobReference.requisition_id == Requisition.id).where(JobReference.id == invite.job_alias))
    _, row = candidate_row(db, invite.candidate_id)
    fields = profile(row) if row else {}
    expired = invite.status == "open" and aware(invite.expires_at) < utcnow()
    now = datetime.now(timezone.utc) + timedelta(minutes=30)
    slots = [slot for slot in invite.slots if invite.status == "open" and not expired and datetime.fromisoformat(slot) > now
             and free(db, invite.customer_id, invite.interviewer_ids, datetime.fromisoformat(slot), invite.duration_minutes)]
    return {"job_title": title, "candidate_name": " ".join(str(fields.get(k) or "") for k in ("firstName", "lastName")).strip(),
            "duration_minutes": invite.duration_minutes, "meeting_platform": invite.meeting_platform, "interview_type": invite.interview_type,
            "note": invite.note, "status": "expired" if expired else invite.status, "available_slots": slots,
            "booked_start": invite.booked_start.isoformat() if invite.booked_start else None, "expires_at": invite.expires_at}


@public.get("/{token}")
def candidate_view(token: str, request: Request, db=Depends(get_db)):
    return public_view(db, by_token(db, request, token))


@public.post("/{token}")
def book(token: str, body: BookInput, request: Request, db=Depends(get_db)):
    from app.core.models import User
    from app.core.notifications import deliver
    from app.modules.recruiting.pipeline_interviews import InterviewPatch, SchedulePatch, create_interview, create_schedule
    invite = by_token(db, request, token, lock=True)
    if invite.status != "open" or aware(invite.expires_at) < utcnow():
        raise HTTPException(409, "This booking link is no longer open")
    starts_at = aware(body.starts_at).astimezone(timezone.utc)
    if starts_at.isoformat() not in invite.slots or starts_at <= datetime.now(timezone.utc) + timedelta(minutes=30):
        raise HTTPException(422, "Choose one of the offered times")
    if not free(db, invite.customer_id, invite.interviewer_ids, starts_at, invite.duration_minutes):
        raise HTTPException(409, "That time was just taken. Please choose another.")
    recruiter = db.get(User, invite.created_by)
    if recruiter is None or not recruiter.active:
        raise HTTPException(409, "This booking link is no longer open")
    from app.core.access import resolve_roles
    recruiter.effective_roles = resolve_roles(db, recruiter)
    local = starts_at.astimezone(IST)
    level, parent = next_round(db, invite.candidate_id, invite.job_alias)
    common = dict(jobId=invite.job_alias, candidateId=invite.candidate_id, interviewDate=starts_at, interviewTime=local.strftime("%I:%M %p").lstrip("0"),
                  duration=str(invite.duration_minutes), reviewer_ids=invite.interviewer_ids, starts_at=starts_at,
                  feedback_due_at=starts_at + timedelta(minutes=invite.duration_minutes, days=1),
                  meetingPlatform=invite.meeting_platform, interviewType=invite.interview_type)
    if parent is None:
        from app.modules.offboarding.router import company
        created = create_interview(InterviewPatch(**common, companyName=company(db)), user=recruiter, db=db)["data"]
    else:
        created = create_schedule(SchedulePatch(**common, interviewId=parent["id"]), user=recruiter, db=db)["data"]
    invite.status, invite.booked_start, invite.booked_at, invite.interview_ref = "booked", starts_at, utcnow(), created["id"]
    message = f"A candidate booked their round {level} interview for {local:%d %b, %I:%M %p} IST."
    for user_id in dict.fromkeys([invite.created_by, *invite.interviewer_ids]):
        # Panel members only see their feedback tasks; the recruiter gets the job's interview list.
        deliver(db, recruiter, user_id, message, f"/RMS/interviews/{invite.job_alias}" if user_id == invite.created_by else "/RMS/feedback")
    from app.core.models import AuditEvent
    db.add(AuditEvent(customer_id=invite.customer_id, actor_id=None, action="interview_invite.booked", resource_type="interview_invites",
                      resource_id=invite.id, correlation_id=getattr(request.state, "correlation_id", invite.id), details={"round": level}))
    return {"status": "booked", "booked_start": starts_at.isoformat(), "round": level}
