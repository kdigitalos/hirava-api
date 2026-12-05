"""Offers for RMS pipeline candidates: draft, approval, private candidate response, letter and hire."""
import hashlib
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO

from fastapi import Depends, HTTPException, Query, Request, Response
from pydantic import Field
from sqlalchemy import func, select

from app.core.access import has_role
from app.core.routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit, find, view
from app.data.database import get_db, utcnow
from app.data.imported import table
from app.modules.recruiting.pipeline_api import candidate as scoped_candidate, job as scoped_job
from app.modules.rms_offers.models import CandidateOffer
from app.modules.rms_offers.service import candidate_row, mark_stage, profile
from app.modules.workforce.imported_assets import insert

router = APIRouter(prefix="/rms/candidate-offers", tags=["Candidate offers"])
public = APIRouter(prefix="/careers/offer-links", tags=["Candidate offer response"])
read = require("hr", "recruiter", "finance", module="rms")
write = require("recruiter", module="rms")
approve_access = require("hr", "finance", module="rms")
hire_access = require("hr", module="rms")
OPEN = ("draft", "approved", "sent")
LINK_DAYS = 14


class OfferInput(Input):
    candidate_id: int = Field(gt=0)
    designation: str = Field(min_length=2, max_length=200)
    department: str = Field(default="", max_length=200)
    annual_ctc: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", pattern="^[A-Z]{3}$")
    joining_date: date
    terms: str = Field(default="", max_length=10000)


class Withdraw(Input):
    reason: str = Field(min_length=3, max_length=2000)


class Hire(Input):
    employee_code: str = Field(min_length=1, max_length=100)


class CandidateResponse(Input):
    accept: bool
    full_name: str = Field(min_length=2, max_length=200)
    note: str = Field(default="", max_length=2000)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def candidate_name(row):
    details = profile(row)
    name = " ".join(str(details.get(key) or "").strip() for key in ("firstName", "lastName")).strip()
    return name or str(details.get("name") or details.get("fullName") or "Candidate").strip()


def offer_view(db, offer):
    _, row = candidate_row(db, offer.candidate_id)
    details = profile(row) if row else {}
    data = view(offer, exclude=("link_hash",))
    data["candidate"] = {"name": candidate_name(row) if row else "Candidate", "email": details.get("email"),
                         "stage": (row["status"] or "Unassessed") if row else None}
    return data


def open_offer(db, customer_id, candidate_id):
    return db.scalar(select(CandidateOffer).where(CandidateOffer.customer_id == customer_id,
        CandidateOffer.candidate_id == candidate_id, CandidateOffer.status.in_((*OPEN, "accepted"))))


@router.get("")
def offers(candidate_id: int | None = Query(None, gt=0), status: str | None = Query(None, max_length=20),
           user=Depends(read), db=Depends(get_db)):
    query = select(CandidateOffer).where(CandidateOffer.customer_id == user.customer_id)
    if candidate_id:
        scoped_candidate(db, user, candidate_id)
        query = query.where(CandidateOffer.candidate_id == candidate_id)
    if status:
        query = query.where(CandidateOffer.status == status)
    return [offer_view(db, row) for row in db.scalars(query.order_by(CandidateOffer.created_at.desc()).limit(200))]


@router.post("", status_code=201)
def create_offer(body: OfferInput, request: Request, user=Depends(write), db=Depends(get_db)):
    _, row = scoped_candidate(db, user, body.candidate_id, lock=True)
    if (row["status"] or "Unassessed") != "Selected":
        raise HTTPException(409, "Move the candidate to Selected before creating an offer")
    if open_offer(db, user.customer_id, body.candidate_id):
        raise HTTPException(409, "This candidate already has an active offer")
    if body.joining_date < datetime.now(timezone.utc).date():
        raise HTTPException(422, "The joining date cannot be in the past")
    offer = CandidateOffer(customer_id=user.customer_id, candidate_id=body.candidate_id, job_alias=row["job_opening_id"],
                           designation=body.designation, department=body.department or None,
                           annual_ctc=format(body.annual_ctc, ".2f"), currency=body.currency,
                           joining_date=body.joining_date, terms=body.terms or None, created_by=user.id)
    db.add(offer)
    audit(db, user, "offer.created", offer, request)
    # HR and Finance approve offers; tell them one is waiting.
    from app.core.notifications import notify_reviewers
    notify_reviewers(db, user, f"An offer for {body.designation} is waiting for approval.",
                     f"/RMS/candidates/{row['job_opening_id']}/{body.candidate_id}")
    return offer_view(db, offer)


def load(db, user, offer_id, lock=True):
    offer = find(db, CandidateOffer, offer_id, user.customer_id, lock=lock)
    scoped_candidate(db, user, offer.candidate_id)
    return offer


@router.post("/{offer_id}/approve")
def approve(offer_id: str, request: Request, user=Depends(approve_access), db=Depends(get_db)):
    offer = load(db, user, offer_id)
    if offer.status != "draft":
        raise HTTPException(409, "Only draft offers can be approved")
    if offer.created_by == user.id and not has_role(user, "admin"):
        raise HTTPException(403, "A different HR or Finance user must approve this offer")
    offer.status, offer.approved_by = "approved", user.id
    audit(db, user, "offer.approved", offer, request)
    if offer.created_by != user.id:
        from app.core.notifications import deliver
        deliver(db, user, offer.created_by, f"The offer for {offer.designation} was approved and can be sent.",
                f"/RMS/candidates/{offer.job_alias}/{offer.candidate_id}")
    return offer_view(db, offer)


@router.post("/{offer_id}/send")
def send(offer_id: str, request: Request, user=Depends(write), db=Depends(get_db)):
    """Issue a fresh private response link; the candidate moves to Offered."""
    offer = load(db, user, offer_id)
    if offer.status not in ("approved", "sent"):
        raise HTTPException(409, "Approve the offer before sending it")
    token = secrets.token_urlsafe(32)
    offer.link_hash, offer.link_expires_at = digest(token), utcnow() + timedelta(days=LINK_DAYS)
    offer.status, offer.sent_at = "sent", utcnow()
    mark_stage(db, user.id, user.customer_id, offer.candidate_id, "Offered")
    audit(db, user, "offer.sent", offer, request)
    # The link is shown once to staff; only its hash is stored.
    return {**offer_view(db, offer), "response_path": f"/offer#{token}", "link_valid_days": LINK_DAYS}


@router.post("/{offer_id}/withdraw")
def withdraw(offer_id: str, body: Withdraw, request: Request, user=Depends(write), db=Depends(get_db)):
    offer = load(db, user, offer_id)
    if offer.status not in OPEN:
        raise HTTPException(409, "This offer can no longer be withdrawn")
    offer.status, offer.link_hash = "withdrawn", None
    offer.response = {**(offer.response or {}), "withdrawn_reason": body.reason}
    mark_stage(db, user.id, user.customer_id, offer.candidate_id, "Selected")
    audit(db, user, "offer.withdrawn", offer, request, reason=body.reason)
    return offer_view(db, offer)


@router.post("/{offer_id}/hire")
def hire(offer_id: str, body: Hire, request: Request, user=Depends(hire_access), db=Depends(get_db)):
    """Create the HRMS employee record from an accepted offer and mark the candidate Hired."""
    offer = load(db, user, offer_id)
    if offer.status != "accepted":
        raise HTTPException(409, "Only accepted offers can be converted into an employee")
    employees = table(db, "Employee")
    if db.scalar(select(employees.c.id).where(employees.c.employeeCode == body.employee_code).limit(1)):
        raise HTTPException(409, "This employee code is already used")
    _, row = candidate_row(db, offer.candidate_id, lock=True)
    details = profile(row)
    first = str(details.get("firstName") or "").strip() or candidate_name(row).split(" ")[0]
    last = str(details.get("lastName") or "").strip() or " ".join(candidate_name(row).split(" ")[1:]) or "-"
    email = str(details.get("email") or "").strip() or None
    if email and db.scalar(select(employees.c.id).where(employees.c.email == email).limit(1)):
        raise HTTPException(409, "An employee with this email already exists")
    # Match names ignoring case and surrounding spaces, so "engineering" links to the "Engineering" department.
    lookup = lambda model, value: value and value.strip() and db.scalar(
        select(table(db, model).c.id).where(func.lower(func.trim(table(db, model).c.name)) == value.strip().lower()).limit(1))
    # Like adding someone from the directory, a new designation becomes a job title rather than being dropped.
    title_id = lookup("JobTitle", offer.designation) or (insert(db, "JobTitle", {"name": offer.designation})["id"] if offer.designation else None)
    employee = insert(db, "Employee", {
        "employeeCode": body.employee_code, "firstName": first, "lastName": last, "email": email,
        "phone": str(details.get("mobile") or details.get("phone") or "").strip() or None,
        "hireDate": offer.joining_date, "status": "PROBATION", "orgSortOrder": 0,
        "jobTitleId": title_id, "departmentId": lookup("Department", offer.department),
        "employeeDetails": {"source": "rms_offer", "offerId": offer.id, "candidateId": offer.candidate_id}})
    offer.status, offer.employee_id, offer.hired_by, offer.hired_at = "hired", employee["id"], user.id, utcnow()
    mark_stage(db, user.id, user.customer_id, offer.candidate_id, "Hired")
    start_onboarding(db, employee, offer, f"{first} {last}".strip(), email)
    start_probation(db, employee, offer.joining_date)
    audit(db, user, "offer.hired", offer, request, employee_id=employee["id"])
    return {**offer_view(db, offer), "employee": {"id": employee["id"], "employeeCode": body.employee_code}}


def start_onboarding(db, employee, offer, name, email):
    """A hire appears in Onboarding straight away, linked to the new employee, so HR does not re-enter them."""
    from app.data.imported import has_table
    from app.modules.workforce.imported_onboarding import CandidateInput, candidate_values, onboarding_lock
    candidates = table(db, "OnboardingCandidate")
    if not email or not has_table(db, candidates):
        return
    onboarding_lock(db)
    body = CandidateInput(employeeId=employee["id"], email=email, name=name, roleLabel=offer.designation, status="INVITED",
                          details={"startDateIso": offer.joining_date.isoformat(), "departmentLabel": offer.department or "",
                                   "department": offer.department or "", "role": offer.designation,
                                   "roleLabel": offer.designation, "source": "rms_offer"})
    insert(db, "OnboardingCandidate", candidate_values(db, body))


def start_probation(db, employee, joining_date, days=90):
    """New hires join on the standard 90-day probation, with a record HR can confirm or extend."""
    from app.data.imported import has_table
    if not joining_date or not has_table(db, table(db, "ProbationRecord")):
        return
    insert(db, "ProbationRecord", {"employeeId": employee["id"], "reportingManager": "To be assigned", "joiningDate": joining_date,
                                   "probationStart": joining_date, "probationEnd": joining_date + timedelta(days=days - 1),
                                   "extensions": 0, "status": "ACTIVE_PROBATION"})


def offer_company(db, offer):
    """Company named on offers: the organisation profile, else the company on the job, else a neutral phrase."""
    from app.modules.offboarding.router import company
    name = company(db)
    if name != "the Company":
        return name
    from app.modules.recruiting.models import JobReference, Requisition
    job = db.scalar(select(Requisition).join(JobReference, JobReference.requisition_id == Requisition.id)
                    .where(JobReference.id == offer.job_alias, Requisition.customer_id == offer.customer_id))
    return str((job.job_details or {}).get("company_name") or "").strip() or name if job else name


def money(value, currency):
    return f"{currency} {Decimal(value):,.2f}"


def letter_pdf(db, offer, name):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    org, styles, buffer = offer_company(db, offer), getSampleStyleSheet(), BytesIO()
    terms = (offer.terms or "").replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br/>")
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=25 * mm, rightMargin=25 * mm, topMargin=30 * mm, title="Offer Letter", author=org)
    document.build([
        Paragraph(org, styles["Title"]), Spacer(1, 6 * mm), Paragraph(f"Date: {utcnow():%d %B %Y}", styles["Normal"]), Spacer(1, 8 * mm),
        Paragraph("<b>Offer of Employment</b>", styles["Heading2"]), Paragraph(f"Dear {name},", styles["Normal"]), Spacer(1, 4 * mm),
        Paragraph(f"We are pleased to offer you the position of <b>{offer.designation}</b>"
                  f"{' in the ' + offer.department + ' department' if offer.department else ''} at {org}.", styles["Normal"]), Spacer(1, 3 * mm),
        Paragraph(f"Your annual cost to company will be <b>{money(offer.annual_ctc, offer.currency)}</b>, and your expected joining date is "
                  f"<b>{offer.joining_date:%d %B %Y}</b>.", styles["Normal"]), Spacer(1, 3 * mm),
        *([Paragraph("<b>Additional terms</b>", styles["Normal"]), Paragraph(terms, styles["Normal"]), Spacer(1, 3 * mm)] if terms else []),
        Paragraph("This offer is subject to verification of your documents and the company's policies. Please confirm your acceptance "
                  "using the link shared with you.", styles["Normal"]), Spacer(1, 16 * mm),
        Paragraph(f"For {org}", styles["Normal"]), Spacer(1, 12 * mm), Paragraph("Authorised Signatory<br/>Human Resources", styles["Normal"])])
    return buffer.getvalue()


@router.get("/{offer_id}/letter")
def letter(offer_id: str, user=Depends(read), db=Depends(get_db)):
    offer = load(db, user, offer_id, lock=False)
    if offer.status == "draft":
        raise HTTPException(409, "Approve the offer before issuing the letter")
    _, row = candidate_row(db, offer.candidate_id)
    return Response(letter_pdf(db, offer, candidate_name(row)), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="offer-letter-{offer.candidate_id}.pdf"'})


@router.get("/{offer_id}/appointment-letter")
def appointment_letter(offer_id: str, user=Depends(read), db=Depends(get_db)):
    """Formal appointment letter once the hire is recorded."""
    offer = load(db, user, offer_id, lock=False)
    if offer.status != "hired":
        raise HTTPException(409, "The appointment letter is issued after the candidate is converted into an employee")
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    _, row = candidate_row(db, offer.candidate_id)
    employees = table(db, "Employee")
    code = db.scalar(select(employees.c.employeeCode).where(employees.c.id == offer.employee_id)) or "-"
    org, styles, buffer, name = offer_company(db, offer), getSampleStyleSheet(), BytesIO(), candidate_name(row)
    department = f" in the {offer.department} department" if offer.department else ""
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=25 * mm, rightMargin=25 * mm, topMargin=30 * mm,
                                 title="Appointment Letter", author=org)
    document.build([
        Paragraph(org, styles["Title"]), Spacer(1, 6 * mm), Paragraph(f"Date: {utcnow():%d %B %Y}", styles["Normal"]), Spacer(1, 8 * mm),
        Paragraph("<b>Letter of Appointment</b>", styles["Heading2"]), Paragraph(f"Dear {name},", styles["Normal"]), Spacer(1, 4 * mm),
        Paragraph(f"Further to your acceptance of our offer, we are pleased to appoint you as <b>{offer.designation}</b>{department} "
                  f"with effect from <b>{offer.joining_date:%d %B %Y}</b>. Your employee code is <b>{code}</b>.", styles["Normal"]),
        Spacer(1, 3 * mm),
        Paragraph(f"Your annual cost to company is <b>{money(offer.annual_ctc, offer.currency)}</b>. You will be on probation as per "
                  "company policy, after which your confirmation will be communicated in writing.", styles["Normal"]),
        Spacer(1, 3 * mm),
        Paragraph("Your employment is governed by the company policies in force from time to time. Please bring your identity, "
                  "address and education documents on your joining day.", styles["Normal"]), Spacer(1, 16 * mm),
        Paragraph(f"For {org}", styles["Normal"]), Spacer(1, 12 * mm), Paragraph("Authorised Signatory<br/>Human Resources", styles["Normal"])])
    return Response(buffer.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="appointment-letter-{code}.pdf"'})


def by_token(db, request, token, lock=False):
    query = select(CandidateOffer).where(CandidateOffer.customer_id == request.app.state.settings.customer_id,
                                         CandidateOffer.link_hash == digest(token))
    offer = db.scalar(query.with_for_update() if lock else query)
    if offer is None or offer.link_expires_at is None:
        raise HTTPException(404, "This offer link is not valid")
    expires = offer.link_expires_at if offer.link_expires_at.tzinfo else offer.link_expires_at.replace(tzinfo=timezone.utc)
    if offer.status == "sent" and expires < datetime.now(timezone.utc):
        raise HTTPException(410, "This offer link has expired. Contact the recruiter for a new link.")
    return offer


def public_view(db, offer):
    _, row = candidate_row(db, offer.candidate_id)
    return {"company": offer_company(db, offer), "candidate_name": candidate_name(row), "designation": offer.designation,
            "department": offer.department, "annual_ctc": offer.annual_ctc, "currency": offer.currency,
            "joining_date": offer.joining_date.isoformat(), "terms": offer.terms, "status": offer.status,
            "responded_at": offer.responded_at}


@public.get("/{token}")
def candidate_offer(token: str, request: Request, db=Depends(get_db)):
    return public_view(db, by_token(db, request, token))


@public.get("/{token}/letter")
def candidate_letter(token: str, request: Request, db=Depends(get_db)):
    offer = by_token(db, request, token)
    _, row = candidate_row(db, offer.candidate_id)
    return Response(letter_pdf(db, offer, candidate_name(row)), media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="offer-letter.pdf"'})


@public.post("/{token}/respond")
def respond(token: str, body: CandidateResponse, request: Request, db=Depends(get_db)):
    offer = by_token(db, request, token, lock=True)
    if offer.status != "sent":
        raise HTTPException(409, "This offer has already been answered or is no longer open")
    offer.status = "accepted" if body.accept else "declined"
    offer.responded_at = utcnow()
    offer.response = {"accepted": body.accept, "signed_name": body.full_name, "note": body.note,
                      "ip": request.client.host if request.client else None}
    if not body.accept:
        mark_stage(db, offer.created_by, offer.customer_id, offer.candidate_id, "Rejected")
    from app.core.notifications import deliver
    from app.core.models import User
    creator = db.get(User, offer.created_by)
    if creator is not None:
        deliver(db, creator, creator.id, f"{body.full_name} {offer.status} the offer for {offer.designation}.",
                "/RMS/candidates")
    return public_view(db, offer)


# ---------------- Application status for public applicants ----------------
CANDIDATE_STAGES = {"": "Under review", "Unassessed": "Under review", "Shortlisted": "Under review",
                    "Interviewed": "Interviewing", "Selected": "Final decision in progress", "Offered": "Offer sent",
                    "Hired": "Hired", "Rejected": "Not progressing", "Withdrawn": "Withdrawn"}


def issue_status_link(db, customer_id, candidate_id):
    from app.modules.rms_offers.models import ApplicationStatusLink
    token = secrets.token_urlsafe(32)
    db.add(ApplicationStatusLink(customer_id=customer_id, candidate_id=candidate_id, link_hash=digest(token)))
    return token


@public.get("/status/{token}")
def application_status(token: str, request: Request, db=Depends(get_db)):
    """Candidate-friendly stage only: no notes, scores, interviewers or internal stage names."""
    from app.modules.recruiting.models import JobReference, Requisition
    from app.modules.rms_offers.models import ApplicationStatusLink
    link = db.scalar(select(ApplicationStatusLink).where(ApplicationStatusLink.customer_id == request.app.state.settings.customer_id,
                                                         ApplicationStatusLink.link_hash == digest(token)))
    if link is None:
        raise HTTPException(404, "This status link is not valid")
    _, row = candidate_row(db, link.candidate_id)
    if row is None:
        raise HTTPException(404, "This application is no longer available")
    title = db.scalar(select(Requisition.title).join(JobReference, JobReference.requisition_id == Requisition.id)
                      .where(JobReference.id == row["job_opening_id"]))
    return {"job_title": title, "applied_on": row["created_at"], "candidate_name": candidate_name(row),
            "status": CANDIDATE_STAGES.get((row["status"] or "").strip(), "Under review")}
