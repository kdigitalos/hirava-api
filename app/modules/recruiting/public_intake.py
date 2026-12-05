"""Anonymous intake into the existing RMS pipeline; no login account is created."""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO
from time import monotonic
from uuid import uuid4
import logging

from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import Column, DateTime, Integer, JSON, MetaData, String, Table, select
from starlette.datastructures import UploadFile

from app.core import object_storage
from app.core.security import require
from app.data.database import get_db
from app.modules.recruiting.models import JobReference, Requisition


def pipeline_table(db):
    # This is an existing imported table, deliberately not part of native migrations.
    return Table("rms_candidate", MetaData(),
        Column("id", Integer, primary_key=True), Column("job_opening_id", Integer),
        Column("object", JSON), Column("questions", JSON), Column("status", String),
        Column("contacted", String), Column("updated_by", String),
        Column("created_at", DateTime), Column("updated_at", DateTime),
        schema="public" if db.bind.dialect.name == "postgresql" else None)


def published_job(db, alias, settings):
    job = db.scalar(select(Requisition).join(JobReference, JobReference.requisition_id == Requisition.id)
        .where(JobReference.id == alias, Requisition.customer_id == settings.customer_id,
               Requisition.status == "published").with_for_update())
    if not settings.rms_enabled or not job:
        raise HTTPException(404, "This job is no longer accepting applications.")
    return job


ANSWER_LIMITS = {"short_text": 500, "long_text": 5000}


def application_questions(job):
    questions = (job.job_details or {}).get("application_questions")
    return [q for q in questions if isinstance(q, dict) and q.get("id")] if isinstance(questions, list) else []


def read_answers(form, questions):
    """Validate answers posted as q_<id> and snapshot each question's wording with its answer."""
    answers = []
    for question in questions:
        kind, label, options = question.get("type"), question.get("label", "Question"), question.get("options") or []
        values = [str(v).strip() for v in form.getlist(f"q_{question['id']}") if isinstance(v, str) and str(v).strip()]
        if kind != "multiple_choice" and len(values) > 1:
            raise HTTPException(422, f"Give one answer for “{label}”.")
        answer = values if kind == "multiple_choice" else (values[0] if values else "")
        if not answer:
            if question.get("required"):
                raise HTTPException(422, f"Answer the question “{label}”.")
            answers.append({"id": question["id"], "question": label, "type": kind, "answer": answer})
            continue
        if kind in ANSWER_LIMITS and len(answer) > ANSWER_LIMITS[kind]:
            raise HTTPException(422, f"Keep your answer to “{label}” under {ANSWER_LIMITS[kind]} characters.")
        if kind == "yes_no" and answer not in ("Yes", "No"):
            raise HTTPException(422, f"Answer Yes or No for “{label}”.")
        if kind == "single_choice" and answer not in options or kind == "multiple_choice" and (
                len(set(answer)) != len(answer) or any(value not in options for value in answer)):
            raise HTTPException(422, f"Choose from the listed options for “{label}”.")
        if kind == "number":
            try:
                number = Decimal(answer)
            except InvalidOperation:
                number = None
            if number is None or not number.is_finite() or abs(number) >= 10 ** 12 or len(answer) > 30:
                raise HTTPException(422, f"Enter a number for “{label}”.")
        if kind == "date":
            try:
                date.fromisoformat(answer)
            except ValueError:
                raise HTTPException(422, f"Enter a valid date for “{label}”.") from None
        answers.append({"id": question["id"], "question": label, "type": kind, "answer": answer})
    return answers


# Optional facts used to compare an applicant with the job: (form name, profile name, label, kind, maximum).
STANDARD_FIELDS = (("total_experience", "totalExperience", "Total experience (years)", "number", 60),
                   ("notice_period", "noticePeriod", "Notice period (days)", "number", 365),
                   ("current_job_title", "currentJobTitle", "Current job title", "text", 255),
                   ("current_company", "currentCompany", "Current company", "text", 255),
                   ("current_ctc", "currentCTC", "Current CTC (per year)", "number", 10 ** 10),
                   ("expected_ctc", "expectedCTC", "Expected CTC (per year)", "number", 10 ** 10),
                   ("current_location", "currentLocation", "Current location", "text", 100),
                   ("location_preference", "locationPreference", "Location preference", "text", 255),
                   ("skills", "skills", "Key skills", "text", 500),
                   ("linkedin", "linkedInID", "LinkedIn profile URL", "text", 255),
                   ("referred_by", "referredBy", "Referred by", "text", 255),
                   ("available_time", "availableTime", "Available time for a call", "text", 100),
                   ("gender", "gender", "Gender", "choice", 50),
                   ("date_of_birth", "dateOfBirth", "Date of birth", "date", 0))
# Sensitive personal data: off unless the recruiter switches it on for a job.
HIDDEN_BY_DEFAULT = {"gender", "date_of_birth"}
GENDERS = ("Female", "Male", "Other", "Prefer not to say")


def standard_settings(job):
    """Per-job show/required for each standard field. Missing settings: shown (gender and date of birth hidden), optional."""
    stored = (job.job_details or {}).get("standard_fields") if job is not None else None
    stored = stored if isinstance(stored, dict) else {}
    settings = {}
    for key, *_ in STANDARD_FIELDS:
        value = stored.get(key) if isinstance(stored.get(key), dict) else {}
        show = value["show"] is True if isinstance(value.get("show"), bool) else key not in HIDDEN_BY_DEFAULT
        settings[key] = {"show": show, "required": show and value.get("required") is True}
    return settings


def standard_fields_view(job):
    """The standard fields as the public apply form should show them, in form order."""
    settings = standard_settings(job)
    return [{"key": key, "label": label, "type": kind, **settings[key]} for key, _, label, kind, _ in STANDARD_FIELDS]


def read_standard(form, settings=None):
    values = []
    for key, name, label, kind, limit in STANDARD_FIELDS:
        setting = (settings or {}).get(key, {"show": True, "required": False})
        if not setting["show"]:
            continue  # hidden on this job: ignore anything posted
        raw = str(form.get(key, "") or "").strip()
        if not raw:
            if setting["required"]:
                raise HTTPException(422, f"Enter your {label[0].lower() + label[1:]}.")
            continue
        if kind == "text":
            if len(raw) > limit:
                raise HTTPException(422, f"Keep {label.lower()} under {limit} characters.")
        elif kind == "choice":
            if raw not in GENDERS:
                raise HTTPException(422, f"Choose one of the listed options for {label.lower()}.")
        elif kind == "date":
            try:
                born = date.fromisoformat(raw)
            except ValueError:
                raise HTTPException(422, f"Enter a valid {label.lower()}.") from None
            if not 14 <= (date.today() - born).days / 365.25 <= 100:
                raise HTTPException(422, f"Enter a valid {label.lower()}.")
        else:
            try:
                value = Decimal(raw)
            except InvalidOperation:
                value = None
            if value is None or not value.is_finite() or value < 0 or value > limit or len(raw) > 20:
                raise HTTPException(422, f"Enter a valid number for {label.lower()}.")
            raw = format(value.normalize(), "f")
        values.append(field(name, label, raw, kind))
    return values


def field(name, label, value, kind="text"):
    return {"name": name, "label": label, "value": value, "type": kind, "isChecked": True, "mandator": False}


async def submit_public(alias: int, request: Request, db=Depends(get_db)):
    settings = request.app.state.settings
    # Bounded application-wide throttle also works behind the local BFF without trusting forwarded IPs.
    with request.app.state.login_lock:
        now = monotonic()
        attempts = [t for t in getattr(request.app.state, "public_intake_attempts", []) if now - t < 60]
        if len(attempts) >= 20:
            raise HTTPException(429, "Too many applications at once. Please wait a minute and try again.")
        request.app.state.public_intake_attempts = attempts + [now]
    parent = published_job(db, alias, settings)
    limit = min(settings.max_upload_bytes, 5 * 1024 * 1024)
    # Bound the entire multipart body, including requests without Content-Length.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit + 64 * 1024:
            raise HTTPException(413, "Your resume must be a PDF, PNG or JPEG no larger than 5 MB.")
    request._body = bytes(body)
    questions = application_questions(parent)
    # Six fixed fields, plus one per question and one per ticked choice.
    max_fields = 6 + len(STANDARD_FIELDS) + len(questions) + sum(len(q.get("options") or []) for q in questions if q.get("type") == "multiple_choice")
    async with request.form(max_files=1, max_fields=max_fields) as form:
        name, email, phone = (str(form.get(k, "")).strip() for k in ("name", "email", "phone"))
        if not 2 <= len(name) <= 200:
            raise HTTPException(422, "Enter your full name (2 to 200 characters).")
        try:
            email = str(TypeAdapter(EmailStr).validate_python(email)).lower()
        except ValidationError:
            raise HTTPException(422, "Enter a valid email address.") from None
        if not 7 <= len(''.join(c for c in phone if c.isdigit())) <= 15 or len(phone) > 30 or any(c not in "0123456789+()- ." for c in phone):
            raise HTTPException(422, "Enter a valid phone number, including your country code.")
        answers = read_answers(form, questions)
        standard = read_standard(form, standard_settings(parent))
        if form.get("consent") != "on":
            raise HTTPException(422, "Please agree to share your details with the hiring team.")
        ai_consent = str(form.get("ai_consent", ""))
        resume = form.get("resume")
        if not isinstance(resume, UploadFile) or not (resume.filename or "").lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
            raise HTTPException(422, "Attach your resume as a PDF, PNG or JPEG file.")
        content = await resume.read(limit + 1)
        if len(content) > limit:
            raise HTTPException(413, "Your resume must be no larger than 5 MB.")
        if not (resume.filename or "").lower().endswith(".pdf"):
            from app.agents.ocr import image_pdf
            try:
                content = image_pdf(content)
            except Exception:
                raise HTTPException(422, "Use a valid single PNG or JPEG image of at most 20 megapixels.") from None
            if len(content) > limit:
                raise HTTPException(413, "Converted resume exceeds 5 MB. Upload a smaller image.")
        if not content.startswith(b"%PDF-") or b"%%EOF" not in content[-2048:]:
            raise HTTPException(422, "This file is not a valid PDF. Please choose a PDF resume.")
    table = pipeline_table(db)
    # The job lock serializes guest retries, including concurrent submissions.
    existing = db.execute(select(table.c.object).where(table.c.job_opening_id == alias)).scalars()
    for profile in existing:
        if isinstance(profile, list) and any(f.get("name") == "email" and str(f.get("value", "")).lower() == email for f in profile if isinstance(f, dict)):
            return {"message": "Your application has been received. The hiring team will review it."}
    if not settings.aws_bucket_name:
        raise HTTPException(503, "Resume storage is temporarily unavailable. Please try again later.")
    receipt = uuid4().hex
    key = f"resumes/{receipt}.pdf"
    object_storage.upload(settings, key, BytesIO(content))
    now = datetime.now(timezone.utc)
    first, _, last = name.partition(" ")
    from app.agents.intake import intake_offer, queue_intake
    offer = intake_offer(settings, db) if 50 <= len((parent.description or "").strip()) <= 20000 else None
    opted_in = bool(offer and ai_consent == offer["consent_token"])
    consent_text = (f"Agreed to resume and job-description processing by {offer['provider']}; "
                    f"{offer['notice_version']}; {now.isoformat()}" if opted_in else "Not opted in to automatic AI screening.")
    profile = [field("firstName", "First name", first), field("lastName", "Last name", last),
        field("email", "Email", email, "email"), field("mobile", "Phone", phone, "tel"), *standard,
        {**field("resume", "Resume", f"/api/v1/careers/resumes/{receipt}", "file"), "fileName": "resume.pdf"},
        field("consent", "Application consent", "Agreed to share profile with the hiring team for this application; careers-application-v1; " + now.isoformat()),
        field("aiConsent", "Automatic AI screening consent", consent_text)]
    try:
        inserted = db.execute(table.insert().values(job_opening_id=alias, object=profile, questions=answers,
            status="", contacted="Not contacted", updated_by="public-application",
            created_at=now, updated_at=now).returning(table)).mappings().one()
        from app.agents.tracking import activity
        activity(db, settings.customer_id, None, "application_created", inserted["id"], alias, after="Unassessed")
        from app.modules.rms_offers.router import issue_status_link
        status_token = issue_status_link(db, settings.customer_id, inserted["id"])
        # The job's recruiter (or whoever opened it) hears about each new applicant in the app.
        from types import SimpleNamespace
        from app.core.notifications import deliver
        owner = (parent.job_details or {}).get("recruiter_id") or parent.requested_by
        deliver(db, SimpleNamespace(customer_id=settings.customer_id), owner,
                f"{name} applied for {parent.title}.", f"/RMS/candidates/{alias}")
        if opted_in:
            try:
                with db.begin_nested():
                    queue_intake(db, request, parent, inserted, offer, consent_text)
            except Exception:
                # A queue outage must not discard an otherwise valid application.
                logging.getLogger(__name__).error("Intake screening queue failed; application retained for manual review")
                from app.core.models import AuditEvent
                db.add(AuditEvent(customer_id=settings.customer_id, actor_id=None,
                    action="screening.intake_queue_failed", resource_type="candidate", resource_id=str(inserted["id"]),
                    correlation_id=request.state.correlation_id, details={"manual_review_required": True}))
        db.commit()  # Commit before acknowledging; remove an orphan object on a failed write.
    except Exception:
        db.rollback()
        try:
            object_storage.s3_client(settings).delete_object(Bucket=settings.aws_bucket_name,
                Key=object_storage.object_key(settings, key))
        except Exception:
            pass
        raise
    return {"message": "Your application has been received. The hiring team will review it.",
            "status_path": f"/application-status#{status_token}"}


def staff_resume(receipt: str, request: Request, preview: bool = False, user=Depends(require("admin", "hr", "recruiter", module="rms")), db=Depends(get_db)):
    if len(receipt) != 32 or any(c not in "0123456789abcdef" for c in receipt):
        raise HTTPException(404, "Resume not found")
    table = pipeline_table(db)
    records = db.execute(select(table.c.object).join(JobReference, JobReference.id == table.c.job_opening_id)
        .join(Requisition, Requisition.id == JobReference.requisition_id)
        .where(Requisition.customer_id == user.customer_id)).scalars()
    url = f"/api/v1/careers/resumes/{receipt}"
    if not any(isinstance(profile, list) and any(isinstance(f, dict) and f.get("name") == "resume" and f.get("value") == url for f in profile) for profile in records):
        raise HTTPException(404, "Resume not found")
    stream = object_storage.download(request.app.state.settings, f"resumes/{receipt}.pdf")
    def chunks():
        try:
            while chunk := stream.read(64 * 1024):
                yield chunk
        finally:
            stream.close()
    disposition = "inline" if preview else "attachment"
    return StreamingResponse(chunks(), media_type="application/pdf", headers={"Content-Disposition": f'{disposition}; filename="resume.pdf"'})
