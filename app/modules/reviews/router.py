"""360 degree performance reviews.

HR runs cycles. Each participant reviews themselves and nominates peers; their manager and (optionally) their
direct reports also give feedback. Peer and direct-report answers are shown only as averages and unattributed
comments, and only once at least two people in that group have answered. The manager gives the final rating;
HR releases results to employees."""
from collections import defaultdict
from datetime import date, datetime, timezone
from statistics import mean
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from pydantic import Field, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.access import has_role
from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from app.data.imported import find as find_imported, table
from app.modules.reviews.models import ReviewCycle, ReviewParticipant, ReviewRequest

router = APIRouter(prefix="/api/reviews", tags=["Performance reviews"])
staff = require("hr", "manager", "employee", module="hrms")
hr = require("hr", module="hrms")
ANONYMITY_MINIMUM = 2
DEFAULT_QUESTIONS = [
    {"title": "Quality of work", "description": "Accuracy, thoroughness and standard of output."},
    {"title": "Ownership", "description": "Takes responsibility and follows through without reminders."},
    {"title": "Collaboration", "description": "Works well with others and shares knowledge."},
    {"title": "Communication", "description": "Clear, timely and respectful in writing and in person."},
    {"title": "Problem solving", "description": "Finds root causes and practical solutions."},
    {"title": "Growth", "description": "Learns new skills and acts on feedback."},
]


class Question(Input):
    id: str = Field(default="", max_length=40)
    title: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=500)


class CycleInput(Input):
    name: str = Field(min_length=3, max_length=160)
    period_start: date
    period_end: date
    feedback_due: date
    manager_due: date
    questions: list[Question] = Field(default_factory=lambda: [Question(**q) for q in DEFAULT_QUESTIONS], min_length=1, max_length=20)
    min_peers: int = Field(default=3, ge=0, le=10)
    max_peers: int = Field(default=5, ge=0, le=15)
    include_direct_reports: bool = True

    @model_validator(mode="after")
    def ordered(self):
        if self.period_end < self.period_start or self.manager_due < self.feedback_due:
            raise ValueError("Check the dates: the period must end after it starts and manager reviews come after feedback")
        if self.max_peers < self.min_peers:
            raise ValueError("Maximum peers must be at least the minimum")
        return self


class LaunchInput(Input):
    employee_ids: list[str] = Field(default_factory=list, max_length=2000)


class PeersInput(Input):
    employee_ids: list[str] = Field(max_length=15)


class AnswersInput(Input):
    answers: dict[str, dict] = Field(default_factory=dict)


class DeclineInput(Input):
    reason: str = Field(min_length=3, max_length=1000)


class FinalInput(Input):
    final_rating: float = Field(ge=1, le=5)
    summary: str = Field(min_length=10, max_length=5000)


def names(db, ids):
    employees = table(db, "Employee")
    ids = [i for i in set(ids) if i]
    return {row[0]: {"id": row[0], "name": f"{row[1]} {row[2]}".strip(), "employeeCode": row[3]} for row in db.execute(
        select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode).where(employees.c.id.in_(ids)))} if ids else {}


def me(db, user):
    own = linked_employee(db, user, required=False)
    return own["id"] if own else None


def notify_employee(db, actor, employee_id, message, href="/HRMS/reviews"):
    from app.core.notifications import deliver
    from app.modules.offboarding.service import linked_account
    employee = find_imported(db, "Employee", employee_id, required=False)
    account = linked_account(db, employee, actor.customer_id) if employee else None
    if account is not None and account.id != actor.id:
        deliver(db, actor, account.id, message, href)


def cycle_view(db, cycle):
    data = view(cycle)
    counts = dict(db.execute(select(ReviewRequest.status, func.count()).where(ReviewRequest.cycle_id == cycle.id).group_by(ReviewRequest.status)).all())
    participants = db.scalar(select(func.count()).select_from(ReviewParticipant).where(ReviewParticipant.cycle_id == cycle.id)) or 0
    finalized = db.scalar(select(func.count()).select_from(ReviewParticipant).where(ReviewParticipant.cycle_id == cycle.id,
                                                                                   ReviewParticipant.status == "finalized")) or 0
    data["progress"] = {"participants": participants, "finalized": finalized, "requests": sum(counts.values()),
                        "submitted": counts.get("submitted", 0), "pending": counts.get("pending", 0)}
    return data


# ---- HR: cycles -------------------------------------------------------------------------------------

@router.get("/cycles")
def cycles(user=Depends(staff), db=Depends(get_db)):
    query = select(ReviewCycle).where(ReviewCycle.customer_id == user.customer_id)
    if has_role(user, "hr", "admin"):
        return [cycle_view(db, cycle) for cycle in db.scalars(query.order_by(ReviewCycle.created_at.desc()))]
    # Everyone else sees only the cycles they take part in: as the reviewee, a reviewer or the manager.
    own = me(db, user)
    if not own:
        return []
    involved = select(ReviewParticipant.cycle_id).where(ReviewParticipant.customer_id == user.customer_id, or_(
        ReviewParticipant.employee_id == own, ReviewParticipant.manager_employee_id == own)).union(
        select(ReviewRequest.cycle_id).where(ReviewRequest.customer_id == user.customer_id, ReviewRequest.reviewer_employee_id == own))
    rows = db.scalars(query.where(ReviewCycle.status != "draft", ReviewCycle.id.in_(involved)).order_by(ReviewCycle.created_at.desc()))
    return [{key: value for key, value in view(cycle).items() if key != "created_by"} for cycle in rows]


@router.get("/default-questions")
def default_questions(user=Depends(hr)):
    return DEFAULT_QUESTIONS


@router.post("/cycles", status_code=201)
def create_cycle(body: CycleInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    questions = [{"id": q.id or uuid4().hex[:8], "title": q.title, "description": q.description} for q in body.questions]
    if len({q["id"] for q in questions}) != len(questions):
        raise HTTPException(422, "Question ids must be unique")
    cycle = ReviewCycle(customer_id=user.customer_id, created_by=user.id, status="draft", **body.model_dump(exclude={"questions"}), questions=questions)
    db.add(cycle)
    audit(db, user, "review.cycle_created", cycle, request, name=body.name)
    db.flush()
    return cycle_view(db, cycle)


@router.post("/cycles/{cycle_id}/launch")
def launch(cycle_id: str, body: LaunchInput, request: Request, user=Depends(hr), db=Depends(get_db)):
    cycle = find(db, ReviewCycle, cycle_id, user.customer_id, lock=True)
    if cycle.status != "draft":
        raise HTTPException(409, "Only a draft cycle can be launched")
    employees = table(db, "Employee")
    # People who join after the review period ends have nothing to be reviewed on yet.
    query = select(employees.c.id, employees.c.reportsToEmployeeId).where(
        employees.c.status != "TERMINATED", or_(employees.c.hireDate.is_(None), employees.c.hireDate <= cycle.period_end))
    if body.employee_ids:
        query = query.where(employees.c.id.in_(body.employee_ids))
    people = dict(db.execute(query).all())
    if not people:
        raise HTTPException(422, "Choose at least one active employee")
    reports = defaultdict(list)
    for employee_id, manager_id in db.execute(select(employees.c.id, employees.c.reportsToEmployeeId).where(employees.c.status != "TERMINATED")).all():
        if manager_id:
            reports[manager_id].append(employee_id)
    for employee_id, manager_id in people.items():
        participant = ReviewParticipant(customer_id=user.customer_id, cycle_id=cycle.id, employee_id=employee_id, manager_employee_id=manager_id)
        db.add(participant)
        db.flush()
        reviewers = [(employee_id, "self")] + ([(manager_id, "manager")] if manager_id else [])
        if cycle.include_direct_reports:
            reviewers += [(report, "direct_report") for report in reports.get(employee_id, [])]
        for reviewer, relation in reviewers:
            db.add(ReviewRequest(customer_id=user.customer_id, cycle_id=cycle.id, participant_id=participant.id,
                                 reviewer_employee_id=reviewer, relation=relation))
        notify_employee(db, user, employee_id, f"Performance review cycle '{cycle.name}' has started. Complete your self-review and nominate peers.")
    cycle.status = "active"
    audit(db, user, "review.cycle_launched", cycle, request, participants=len(people))
    db.flush()
    return cycle_view(db, cycle)


@router.post("/cycles/{cycle_id}/close")
def close(cycle_id: str, request: Request, user=Depends(hr), db=Depends(get_db)):
    cycle = find(db, ReviewCycle, cycle_id, user.customer_id, lock=True)
    if cycle.status != "active":
        raise HTTPException(409, "Only an active cycle can be closed")
    cycle.status = "closed"
    for row in db.scalars(select(ReviewRequest).where(ReviewRequest.cycle_id == cycle.id, ReviewRequest.status == "pending")):
        row.status = "expired"
    waiting = defaultdict(int)
    for participant in db.scalars(select(ReviewParticipant).where(ReviewParticipant.cycle_id == cycle.id, ReviewParticipant.status != "finalized")):
        if participant.manager_employee_id:
            waiting[participant.manager_employee_id] += 1
    for manager_id, count in waiting.items():
        notify_employee(db, user, manager_id, f"{cycle.name} is closed. {count} of your team still need a final rating.")
    audit(db, user, "review.cycle_closed", cycle, request)
    return cycle_view(db, cycle)


@router.post("/cycles/{cycle_id}/release")
def release(cycle_id: str, request: Request, user=Depends(hr), db=Depends(get_db)):
    cycle = find(db, ReviewCycle, cycle_id, user.customer_id, lock=True)
    if cycle.status != "closed" or cycle.released_at:
        raise HTTPException(409, "Close the cycle before releasing results, and release only once")
    cycle.released_at = utcnow()
    for participant in db.scalars(select(ReviewParticipant).where(ReviewParticipant.cycle_id == cycle.id, ReviewParticipant.status == "finalized")):
        notify_employee(db, user, participant.employee_id, f"Your {cycle.name} review results are available.")
    audit(db, user, "review.results_released", cycle, request)
    return cycle_view(db, cycle)


@router.get("/cycles/{cycle_id}/participants")
def participants(cycle_id: str, user=Depends(staff), db=Depends(get_db)):
    """HR sees everyone; managers see their direct reports."""
    cycle = find(db, ReviewCycle, cycle_id, user.customer_id)
    query = select(ReviewParticipant).where(ReviewParticipant.cycle_id == cycle.id)
    if not has_role(user, "hr", "admin"):
        own = me(db, user)
        if not own:
            raise HTTPException(403, "No employee record is linked to your account")
        query = query.where(ReviewParticipant.manager_employee_id == own)
    rows = db.scalars(query).all()
    requests = db.scalars(select(ReviewRequest).where(ReviewRequest.participant_id.in_([row.id for row in rows]))).all() if rows else []
    by_participant = defaultdict(list)
    for item in requests:
        by_participant[item.participant_id].append(item)
    people = names(db, [row.employee_id for row in rows])
    return [{"id": row.id, "employee": people.get(row.employee_id), "status": row.status, "final_rating": row.final_rating,
             "self_done": any(r.relation == "self" and r.status == "submitted" for r in by_participant[row.id]),
             "peers": sum(r.relation == "peer" for r in by_participant[row.id]),
             "submitted": sum(r.status == "submitted" for r in by_participant[row.id]), "requests": len(by_participant[row.id])}
            for row in sorted(rows, key=lambda r: people.get(r.employee_id, {}).get("name", ""))]


# ---- Reviewers: forms to fill ----------------------------------------------------------------------

def request_view(db, item, cycle, subject_names):
    data = {key: getattr(item, key) for key in ("id", "relation", "status", "answers", "submitted_at", "version")}
    participant = db.get(ReviewParticipant, item.participant_id)
    data["subject"] = subject_names.get(participant.employee_id)
    data["cycle"] = {"id": cycle.id, "name": cycle.name, "feedback_due": cycle.feedback_due, "questions": cycle.questions, "status": cycle.status}
    return data


@router.get("/my-tasks")
def my_tasks(user=Depends(staff), db=Depends(get_db)):
    own = me(db, user)
    if not own:
        return []
    items = db.scalars(select(ReviewRequest).join(ReviewCycle, ReviewCycle.id == ReviewRequest.cycle_id).where(
        ReviewRequest.customer_id == user.customer_id, ReviewRequest.reviewer_employee_id == own, ReviewCycle.status == "active",
        ReviewRequest.relation != "manager")).all()
    subjects = names(db, [db.get(ReviewParticipant, item.participant_id).employee_id for item in items])
    return [request_view(db, item, db.get(ReviewCycle, item.cycle_id), subjects) for item in items]


def own_request(db, user, request_id, lock=False):
    item = find(db, ReviewRequest, request_id, user.customer_id, lock=lock)
    if item.reviewer_employee_id != me(db, user):
        raise HTTPException(404, "Review form not found")
    cycle = db.get(ReviewCycle, item.cycle_id)
    if cycle.status != "active" and lock:
        raise HTTPException(409, "This review cycle is closed")
    return item, cycle


def checked_answers(cycle, answers, complete):
    known = {q["id"] for q in cycle.questions}
    cleaned = {}
    for question_id, value in answers.items():
        if question_id not in known or not isinstance(value, dict):
            raise HTTPException(422, "Answer only the questions in this review")
        rating = value.get("rating")
        if rating is not None and (not isinstance(rating, int) or not 1 <= rating <= 5):
            raise HTTPException(422, "Ratings are whole numbers from 1 to 5")
        comment = str(value.get("comment") or "")[:2000]
        cleaned[question_id] = {"rating": rating, "comment": comment}
    if complete and any(cleaned.get(q, {}).get("rating") is None for q in known):
        raise HTTPException(422, "Rate every question before submitting")
    return cleaned


@router.put("/requests/{request_id}")
def save_answers(request_id: str, body: AnswersInput, user=Depends(staff), db=Depends(get_db)):
    item, cycle = own_request(db, user, request_id, lock=True)
    if item.status != "pending":
        raise HTTPException(409, "This review was already submitted")
    item.answers = checked_answers(cycle, body.answers, complete=False)
    return {"id": item.id, "status": item.status, "answers": item.answers}


@router.post("/requests/{request_id}/submit")
def submit(request_id: str, body: AnswersInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    item, cycle = own_request(db, user, request_id, lock=True)
    if item.status != "pending":
        raise HTTPException(409, "This review was already submitted")
    item.answers = checked_answers(cycle, body.answers or item.answers, complete=True)
    item.status, item.submitted_at = "submitted", utcnow()
    audit(db, user, "review.feedback_submitted", item, request, relation=item.relation)
    return {"id": item.id, "status": item.status}


@router.post("/requests/{request_id}/decline")
def decline(request_id: str, body: DeclineInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    item, _ = own_request(db, user, request_id, lock=True)
    if item.relation not in ("peer", "direct_report") or item.status != "pending":
        raise HTTPException(409, "Only pending peer or team feedback can be declined")
    item.status, item.decline_reason = "declined", body.reason.strip()
    audit(db, user, "review.feedback_declined", item, request)
    return {"id": item.id, "status": item.status}


# ---- Participants: peers, results, final rating ------------------------------------------------------

def participant_access(db, user, participant_id, lock=False):
    participant = find(db, ReviewParticipant, participant_id, user.customer_id, lock=lock)
    own = me(db, user)
    relation = "hr" if has_role(user, "hr", "admin") else "self" if own == participant.employee_id else \
        "manager" if own and own == participant.manager_employee_id else None
    if relation is None:
        raise HTTPException(404, "Review not found")
    return participant, db.get(ReviewCycle, participant.cycle_id), relation


@router.get("/mine")
def mine(user=Depends(staff), db=Depends(get_db)):
    """The signed-in employee's own reviews: status, nominated peers and released results."""
    own = me(db, user)
    if not own:
        return []
    rows = db.scalars(select(ReviewParticipant).join(ReviewCycle, ReviewCycle.id == ReviewParticipant.cycle_id).where(
        ReviewParticipant.customer_id == user.customer_id, ReviewParticipant.employee_id == own, ReviewCycle.status != "draft")).all()
    result = []
    for row in rows:
        cycle = db.get(ReviewCycle, row.cycle_id)
        peers = db.scalars(select(ReviewRequest).where(ReviewRequest.participant_id == row.id, ReviewRequest.relation == "peer")).all()
        peer_names = names(db, [p.reviewer_employee_id for p in peers])
        result.append({"id": row.id, "status": row.status, "cycle": cycle_view(db, cycle),
                       "peers": [{"employee": peer_names.get(p.reviewer_employee_id), "status": "requested" if p.status != "declined" else "declined"} for p in peers],
                       "results": results_payload(db, row, cycle, "self") if cycle.released_at and row.status == "finalized" else None})
    return result


@router.get("/colleagues")
def colleagues(user=Depends(staff), db=Depends(get_db)):
    """People who can be nominated as peers."""
    employees = table(db, "Employee")
    own = me(db, user)
    return [{"id": row[0], "name": f"{row[1]} {row[2]}".strip(), "employeeCode": row[3]} for row in db.execute(
        select(employees.c.id, employees.c.firstName, employees.c.lastName, employees.c.employeeCode)
        .where(employees.c.status != "TERMINATED", employees.c.id != own).order_by(employees.c.firstName))]


@router.post("/participants/{participant_id}/peers")
def nominate(participant_id: str, body: PeersInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    participant, cycle, relation = participant_access(db, user, participant_id, lock=True)
    if cycle.status != "active":
        raise HTTPException(409, "Peers can be nominated only while the cycle is active")
    wanted = list(dict.fromkeys(body.employee_ids))
    if participant.employee_id in wanted or (participant.manager_employee_id and participant.manager_employee_id in wanted):
        raise HTTPException(422, "Peers cannot include the employee or their manager")
    if len(wanted) > cycle.max_peers:
        raise HTTPException(422, f"Nominate at most {cycle.max_peers} peers")
    for employee_id in wanted:
        if find_imported(db, "Employee", employee_id)["status"] == "TERMINATED":
            raise HTTPException(422, "Nominate current employees only")
    existing = {r.reviewer_employee_id: r for r in db.scalars(select(ReviewRequest).where(ReviewRequest.participant_id == participant.id, ReviewRequest.relation == "peer"))}
    for employee_id, item in existing.items():
        if employee_id not in wanted:
            if item.status == "submitted":
                raise HTTPException(409, "A peer who already gave feedback cannot be removed")
            db.delete(item)
    for employee_id in wanted:
        if employee_id not in existing:
            db.add(ReviewRequest(customer_id=user.customer_id, cycle_id=cycle.id, participant_id=participant.id, reviewer_employee_id=employee_id,
                                 relation="peer", nominated_by=user.id))
            subject = names(db, [participant.employee_id]).get(participant.employee_id, {}).get("name", "a colleague")
            notify_employee(db, user, employee_id, f"You were asked for feedback on {subject} in {cycle.name}.")
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "This person already gives feedback in another role") from exc
    audit(db, user, "review.peers_nominated", participant, request, by=relation, peers=len(wanted))
    return {"peers": len(wanted)}


def results_payload(db, participant, cycle, viewer):
    items = db.scalars(select(ReviewRequest).where(ReviewRequest.participant_id == participant.id, ReviewRequest.status == "submitted")).all()
    groups = defaultdict(list)
    for item in items:
        groups[item.relation].append(item)
    sections = {}
    for relation in ("self", "manager", "peer", "direct_report"):
        answers = groups.get(relation, [])
        hidden = relation in ("peer", "direct_report") and len(answers) < ANONYMITY_MINIMUM
        if relation == "manager" and viewer == "self":
            hidden = True
        sections[relation] = {"responses": len(answers), "hidden": hidden, "questions": [] if hidden else [
            {"id": q["id"], "title": q["title"],
             "average": round(mean(ratings), 2) if (ratings := [a.answers.get(q["id"], {}).get("rating") for a in answers if a.answers.get(q["id"], {}).get("rating")]) else None,
             "comments": sorted(c for a in answers if (c := (a.answers.get(q["id"], {}).get("comment") or "").strip()))}
            for q in cycle.questions]}
    pending = db.scalar(select(func.count()).select_from(ReviewRequest).where(ReviewRequest.participant_id == participant.id, ReviewRequest.status == "pending")) or 0
    return {"sections": sections, "pending": pending, "final_rating": participant.final_rating, "summary": participant.manager_summary,
            "status": participant.status, "employee": names(db, [participant.employee_id]).get(participant.employee_id),
            "cycle": {"id": cycle.id, "name": cycle.name, "questions": cycle.questions, "status": cycle.status, "released_at": cycle.released_at}}


@router.get("/participants/{participant_id}/results")
def results(participant_id: str, user=Depends(staff), db=Depends(get_db)):
    participant, cycle, relation = participant_access(db, user, participant_id)
    if relation == "self" and not (cycle.released_at and participant.status == "finalized"):
        raise HTTPException(409, "Your results are shared once HR releases them")
    return results_payload(db, participant, cycle, relation)


@router.post("/participants/{participant_id}/finalize")
def finalize(participant_id: str, body: FinalInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    participant, cycle, relation = participant_access(db, user, participant_id, lock=True)
    if relation == "self" or (relation == "hr" and participant.manager_employee_id and me(db, user) != participant.manager_employee_id and not has_role(user, "admin")):
        raise HTTPException(403, "The employee's manager gives the final rating")
    if cycle.status == "draft" or cycle.released_at:
        raise HTTPException(409, "Final ratings can be given while the cycle is open or closed but not released")
    participant.final_rating, participant.manager_summary = round(body.final_rating, 2), body.summary.strip()
    participant.status, participant.finalized_by, participant.finalized_at = "finalized", user.id, utcnow()
    manager_form = db.scalar(select(ReviewRequest).where(ReviewRequest.participant_id == participant.id, ReviewRequest.relation == "manager",
                                                         ReviewRequest.status == "pending"))
    if manager_form is not None:
        manager_form.status, manager_form.submitted_at = "submitted", utcnow()
        manager_form.answers = {q["id"]: {"rating": round(body.final_rating), "comment": ""} for q in cycle.questions}
    audit(db, user, "review.finalized", participant, request, rating=participant.final_rating)
    return {"id": participant.id, "status": participant.status, "final_rating": participant.final_rating}
