"""Résumé repository API: every résumé in one searchable library.

Library uploads (no job yet) and job-application résumés share one index (resume_documents). Text and
details are extracted locally (pypdf, local OCR for scans, the known-skill list), never with a paid AI call.
Files are stored like career applications (resumes/<receipt>.pdf), so "Add to job" creates an ordinary
applicant whose résumé opens everywhere it already does.
"""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import logging
import re
from uuid import uuid4

from fastapi import Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select

from app.agents.job_matching import description_skills
from app.core import object_storage
from app.core.compatibility_routing import APIRouter, CompatibilityRoute
from app.core.security import require
from app.data.database import get_db
from app.data.imported import has_table
from app.modules.recruiting.models import JobReference, Requisition
from app.modules.recruiting.pipeline_api import candidates_query, job, profile
from app.modules.recruiting.public_intake import field, pipeline_table
from app.modules.resume_library.models import ResumeDocument

MAX_FILE_BYTES = 5 * 1024 * 1024
SYNC_BATCH = 25


class UploadRoute(CompatibilityRoute):
    max_body_bytes = MAX_FILE_BYTES + 64 * 1024


router = APIRouter(prefix="/api/v1/rms/resumes", tags=["Résumé repository"], route_class=UploadRoute)
staff = require("admin", "hr", "recruiter", module="rms")
log = logging.getLogger(__name__)

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"(?:\+?\d[\d ()-]{8,16}\d)")
YEARS = re.compile(r"(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years?|yrs?)\b", re.I)
NAME_LINE = re.compile(r"^[A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){0,3}$")


# ---------- extraction (local only) ----------

def pdf_bytes(content: bytes, filename: str) -> bytes:
    """Accept a PDF, or a PNG/JPEG converted to PDF, the same rule as the careers form."""
    if not filename.lower().endswith(".pdf"):
        from app.agents.ocr import image_pdf
        try:
            content = image_pdf(content)
        except Exception:
            raise HTTPException(422, "Use a PDF, or a single clear PNG or JPEG image.") from None
        if len(content) > MAX_FILE_BYTES:
            raise HTTPException(413, "The converted résumé is larger than 5 MB.")
    if not content.startswith(b"%PDF-") or b"%%EOF" not in content[-2048:]:
        raise HTTPException(422, "This file is not a valid PDF.")
    return content


def native_text(content: bytes) -> str:
    """Fast text layer only (no OCR): used when indexing application résumés in bulk."""
    from pypdf import PdfReader
    reader = PdfReader(BytesIO(content))
    if reader.is_encrypted:
        return ""
    return "\n".join((page.extract_text() or "") for page in reader.pages[:30])[:60000]


def full_text(content: bytes) -> tuple[str, str]:
    """Text layer first, local OCR for scanned pages. Returns (text, status)."""
    try:
        text = native_text(content)
        if len(text.strip()) >= 80:
            return text, "ok"
        from app.agents.ocr import recognize
        return recognize(content, ".pdf")["text"], "ok"
    except Exception as error:  # an unreadable résumé is still stored and listed
        log.info("resume text extraction failed: %s", type(error).__name__)
        return "", "no_text"


def guess_details(text: str) -> dict:
    """Conservative details from résumé text; anything unsure is left blank for the recruiter."""
    email = EMAIL.search(text)
    phone = next((p.group(0).strip() for p in PHONE.finditer(text) if 10 <= len(re.sub(r"\D", "", p.group(0))) <= 13), None)
    years = YEARS.search(text)
    name = ""
    for line in (l.strip() for l in text.splitlines()[:8]):
        if NAME_LINE.match(line) and not EMAIL.search(line) and len(line) <= 60 and line.lower() not in ("resume", "curriculum vitae", "cv"):
            name = line.title() if line.isupper() else line
            break
    # Contact lines often read "email | phone | City": take a short, letters-only part as the location.
    location = None
    for line in text.splitlines()[:6]:
        if EMAIL.search(line) or PHONE.search(line):
            for part in re.split(r"[|•·,]", line):
                part = part.strip()
                if part and not EMAIL.search(part) and not PHONE.search(part) and re.fullmatch(r"[A-Za-z][A-Za-z .-]{1,40}", part) and part != name:
                    location = part.title() if part.isupper() else part
                    break
        if location:
            break
    return {"name": name, "location": location, "email": email.group(0).lower() if email else None, "phone": phone,
            "experience_years": float(years.group(1)) if years and float(years.group(1)) <= 50 else None,
            "skills": description_skills(text)[:30]}


def split_skills(value) -> list[str]:
    return [s.strip() for s in re.split(r"[,;\n]", str(value or "")) if s.strip()][:30]


def number(value):
    try:
        result = float(value)
        return result if 0 <= result <= 60 else None
    except (TypeError, ValueError):
        return None


# ---------- application indexing ----------

def receipt_of(fields: dict) -> str | None:
    match = re.fullmatch(r"/api/v1/careers/resumes/([0-9a-f]{32})", str(fields.get("resume") or ""))
    return match.group(1) if match else None


def sync_applications(db, request, user, limit=SYNC_BATCH) -> int:
    """Index application résumés not yet in the repository (text layer only, so it stays quick)."""
    table = pipeline_table(db)
    if not has_table(db, table):
        return 0
    known = set(db.scalars(select(ResumeDocument.receipt).where(ResumeDocument.customer_id == user.customer_id)))
    added = 0
    for row in db.execute(candidates_query(table, user).order_by(table.c.created_at.desc())).mappings():
        if added >= limit:
            break
        fields = profile(row)
        receipt = receipt_of(fields)
        if not receipt or receipt in known:
            continue
        known.add(receipt)
        text, status, digest = "", "no_text", None
        try:
            stream = object_storage.download(request.app.state.settings, f"resumes/{receipt}.pdf")
            try:
                content = stream.read()
                digest = sha256(content).hexdigest()
                text = native_text(content)
            finally:
                stream.close()
            status = "ok" if len(text.strip()) >= 50 else "no_text"
        except Exception as error:
            log.info("could not index application resume: %s", type(error).__name__)
            status = "failed"
        skills = split_skills(fields.get("skills")) or description_skills(text)[:30]
        name = " ".join(str(fields.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
        db.add(ResumeDocument(customer_id=user.customer_id, source="application", candidate_id=row["id"],
            receipt=receipt, sha256=digest, name=name[:200], email=(str(fields.get("email") or "").lower() or None),
            phone=str(fields.get("mobile") or "")[:40] or None, location=str(fields.get("currentLocation") or "")[:200] or None,
            experience_years=number(fields.get("totalExperience")), skills=skills, text=text, text_status=status,
            created_at=row["created_at"].replace(tzinfo=timezone.utc) if row["created_at"] and row["created_at"].tzinfo is None else row["created_at"]))
        added += 1
    if added:
        db.flush()
    return added


# ---------- serialisation ----------

def job_titles(db, user) -> dict[int, str]:
    rows = db.execute(select(JobReference.id, Requisition.title).join(Requisition, Requisition.id == JobReference.requisition_id)
        .where(Requisition.customer_id == user.customer_id)).all()
    return {alias: title for alias, title in rows}


def applications_by_candidate(db, user, ids) -> dict[int, dict]:
    table = pipeline_table(db)
    if not ids or not has_table(db, table):
        return {}
    rows = db.execute(candidates_query(table, user).where(table.c.id.in_(ids))).mappings()
    return {r["id"]: {"job_id": r["job_opening_id"], "stage": r["status"] or "Unassessed"} for r in rows}


def serialize(doc: ResumeDocument, titles, apps) -> dict:
    links = []
    ids = ([doc.candidate_id] if doc.candidate_id else []) + [a.get("candidate_id") for a in (doc.added_to or []) if isinstance(a, dict)]
    for cid in ids:
        info = apps.get(cid)
        if info:
            links.append({"candidate_id": cid, "job_id": info["job_id"], "job_title": titles.get(info["job_id"], "Job"), "stage": info["stage"]})
    snippet = re.sub(r"\s+", " ", doc.text or "")[:220]
    return {"id": doc.id, "source": doc.source, "name": doc.name or "Unnamed résumé", "email": doc.email, "phone": doc.phone,
            "location": doc.location, "experience_years": doc.experience_years, "skills": doc.skills or [],
            "file_name": doc.file_name, "size": doc.size, "text_status": doc.text_status, "snippet": snippet,
            "applications": links, "created_at": doc.created_at.isoformat() if doc.created_at else None,
            "file_url": f"/api/v1/rms/resumes/{doc.id}/file"}


def owned(db, user, doc_id, lock=False) -> ResumeDocument:
    query = select(ResumeDocument).where(ResumeDocument.id == doc_id, ResumeDocument.customer_id == user.customer_id)
    doc = db.scalar(query.with_for_update() if lock else query)
    if doc is None:
        raise HTTPException(404, "Résumé not found")
    return doc


# ---------- endpoints ----------

@router.get("")
def list_resumes(request: Request, q: str = Query("", max_length=200), skill: str = Query("", max_length=100),
                 location: str = Query("", max_length=100), min_exp: float | None = Query(None, ge=0, le=60),
                 max_exp: float | None = Query(None, ge=0, le=60), source: str = Query("all", pattern="^(all|upload|application)$"),
                 limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
                 user=Depends(staff), db=Depends(get_db)):
    sync_applications(db, request, user)
    base = select(ResumeDocument).where(ResumeDocument.customer_id == user.customer_id)
    counts = {"all": 0, "upload": 0, "application": 0}
    for kind, total in db.execute(select(ResumeDocument.source, func.count()).where(ResumeDocument.customer_id == user.customer_id)
                                  .group_by(ResumeDocument.source)).all():
        counts[kind] = total
        counts["all"] += total
    query = base
    if source != "all":
        query = query.where(ResumeDocument.source == source)
    for term in [t for t in q.lower().split() if t][:6]:
        like = f"%{term}%"
        query = query.where(or_(func.lower(ResumeDocument.name).like(like), func.lower(ResumeDocument.email).like(like),
                                func.lower(ResumeDocument.text).like(like), func.lower(ResumeDocument.location).like(like)))
    if location.strip():
        query = query.where(func.lower(ResumeDocument.location).like(f"%{location.strip().lower()}%"))
    if min_exp is not None:
        query = query.where(ResumeDocument.experience_years >= min_exp)
    if max_exp is not None:
        query = query.where(ResumeDocument.experience_years <= max_exp)
    docs = db.scalars(query.order_by(ResumeDocument.created_at.desc())).all()
    if skill.strip():
        wanted = skill.strip().lower()
        docs = [d for d in docs if any(wanted == str(s).lower() for s in (d.skills or [])) or wanted in (d.text or "").lower()]
    total = len(docs)
    page = docs[offset:offset + limit]
    titles = job_titles(db, user)
    ids = [d.candidate_id for d in page if d.candidate_id] + [a.get("candidate_id") for d in page for a in (d.added_to or []) if isinstance(a, dict)]
    apps = applications_by_candidate(db, user, [i for i in ids if i])
    top = {}
    for d in docs:
        for s in d.skills or []:
            top[s] = top.get(s, 0) + 1
    return {"data": [serialize(d, titles, apps) for d in page], "total": total, "counts": counts,
            "skills": [s for s, _ in sorted(top.items(), key=lambda kv: -kv[1])[:12]]}


@router.post("/upload", status_code=201)
async def upload_resume(request: Request, file: UploadFile = File(...), user=Depends(staff), db=Depends(get_db)):
    """One résumé per request (the page uploads a batch file by file, with progress)."""
    name = (file.filename or "resume.pdf")[:255]
    if not name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
        raise HTTPException(415, "Upload a PDF, PNG or JPEG résumé.")
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, "Each résumé must be 5 MB or smaller.")
    content = pdf_bytes(content, name)
    settings = request.app.state.settings
    if not settings.aws_bucket_name:
        raise HTTPException(503, "Résumé storage is not configured.")
    digest = sha256(content).hexdigest()
    sync_applications(db, request, user)
    duplicate = db.scalar(select(ResumeDocument).where(ResumeDocument.customer_id == user.customer_id, ResumeDocument.sha256 == digest))
    if duplicate:
        raise HTTPException(409, f"This résumé is already in the repository ({duplicate.name or duplicate.file_name}).")
    text, status = full_text(content)
    details = guess_details(text)
    if details["email"]:
        same = db.scalar(select(ResumeDocument).where(ResumeDocument.customer_id == user.customer_id,
                                                      ResumeDocument.email == details["email"]).limit(1))
        if same:
            where = "from a job application" if same.source == "application" else "in the library"
            raise HTTPException(409, f"{same.name or details['email']} is already in the repository ({where}).")
    receipt = uuid4().hex
    key = f"resumes/{receipt}.pdf"
    object_storage.upload(settings, key, BytesIO(content))
    try:
        doc = ResumeDocument(customer_id=user.customer_id, source="upload", receipt=receipt, file_name=name, size=len(content),
            sha256=digest, name=(details["name"] or re.sub(r"\.(pdf|png|jpe?g)$", "", name, flags=re.I))[:200],
            email=details["email"], phone=details["phone"], location=details["location"], experience_years=details["experience_years"],
            skills=details["skills"], text=text, text_status=status, added_to=[], uploaded_by=user.id,
            updated_at=datetime.now(timezone.utc))
        db.add(doc)
        db.flush()
    except Exception:
        try:
            object_storage.delete(settings, key)
        except Exception:
            pass
        raise
    return {"message": "Résumé added to the repository.", "data": serialize(doc, {}, {})}


@router.get("/{doc_id}/file")
def resume_file(doc_id: str, request: Request, preview: bool = False, user=Depends(staff), db=Depends(get_db)):
    doc = owned(db, user, doc_id)
    stream = object_storage.download(request.app.state.settings, f"resumes/{doc.receipt}.pdf")

    def chunks():
        try:
            while chunk := stream.read(64 * 1024):
                yield chunk
        finally:
            stream.close()
    safe = re.sub(r"[^\w.-]", "_", doc.file_name or "resume.pdf")
    if not safe.lower().endswith(".pdf"):
        safe += ".pdf"
    return StreamingResponse(chunks(), media_type="application/pdf",
        headers={"Content-Disposition": f'{"inline" if preview else "attachment"}; filename="{safe}"'})


class ResumeEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(None, max_length=200)
    email: str | None = Field(None, max_length=320)
    phone: str | None = Field(None, max_length=40)
    location: str | None = Field(None, max_length=200)
    experience_years: float | None = Field(None, ge=0, le=60)
    skills: list[str] | None = Field(None, max_length=30)


@router.patch("/{doc_id}")
def edit_resume(doc_id: str, body: ResumeEdit, user=Depends(staff), db=Depends(get_db)):
    doc = owned(db, user, doc_id, lock=True)
    if doc.source != "upload":
        raise HTTPException(409, "Edit application résumés from the candidate's profile.")
    values = body.model_dump(exclude_unset=True)
    if "email" in values and values["email"] and not EMAIL.fullmatch(values["email"]):
        raise HTTPException(422, "Enter a valid email address.")
    if "skills" in values:
        values["skills"] = [s.strip()[:60] for s in values["skills"] or [] if s.strip()]
    for key, value in values.items():
        setattr(doc, key, (value.lower() if key == "email" and value else value) if value != "" else None if key != "name" else "")
    doc.updated_at = datetime.now(timezone.utc)
    db.flush()
    return {"message": "Résumé details saved.", "data": serialize(doc, {}, {})}


class AddToJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: int = Field(gt=0)


@router.post("/{doc_id}/add-to-job", status_code=201)
def add_to_job(doc_id: str, body: AddToJob, user=Depends(staff), db=Depends(get_db)):
    doc = owned(db, user, doc_id, lock=True)
    parent = job(db, user, body.job_id, lock=True)
    if parent.status != "published":
        raise HTTPException(409, "Only published jobs can receive candidates.")
    if not doc.email:
        raise HTTPException(422, "Add the candidate's email to this résumé first (Edit details).")
    table = pipeline_table(db)
    for existing in db.execute(select(table.c.object).where(table.c.job_opening_id == body.job_id)).scalars():
        if isinstance(existing, list) and any(isinstance(f, dict) and f.get("name") == "email" and str(f.get("value", "")).lower() == doc.email for f in existing):
            raise HTTPException(409, "This person has already applied for that job.")
    first, _, last = (doc.name or "").partition(" ")
    now = datetime.now(timezone.utc)
    fields = [field("firstName", "First name", first), field("lastName", "Last name", last),
              field("email", "Email", doc.email, "email"), field("mobile", "Phone", doc.phone or "", "tel")]
    if doc.experience_years is not None:
        fields.append(field("totalExperience", "Total experience (years)", format(doc.experience_years, "g"), "number"))
    if doc.location:
        fields.append(field("currentLocation", "Current location", doc.location))
    if doc.skills:
        fields.append(field("skills", "Key skills", ", ".join(doc.skills)))
    fields.append({**field("resume", "Resume", f"/api/v1/careers/resumes/{doc.receipt}", "file"), "fileName": doc.file_name or "resume.pdf"})
    fields.append(field("source", "Source", "Résumé repository"))
    row = db.execute(table.insert().values(job_opening_id=body.job_id, object=fields, questions={}, status="",
        contacted="Not contacted", updated_by=user.id, created_at=now, updated_at=now).returning(table)).mappings().one()
    from app.agents.tracking import activity
    activity(db, user.customer_id, user.id, "application_created", row["id"], body.job_id, after="Unassessed")
    if doc.source == "upload":
        doc.added_to = [*(doc.added_to or []), {"candidate_id": row["id"], "job_id": body.job_id}]
        doc.updated_at = now
    db.flush()
    return {"message": f"Added to {parent.title}.", "candidate_id": row["id"], "job_id": body.job_id,
            "profile_path": f"/RMS/candidates/{body.job_id}/{row['id']}"}


@router.delete("/{doc_id}")
def delete_resume(doc_id: str, request: Request, user=Depends(staff), db=Depends(get_db)):
    doc = owned(db, user, doc_id, lock=True)
    if doc.source != "upload":
        raise HTTPException(409, "Application résumés are removed with the candidate's data (Data privacy).")
    keep_file = bool(doc.added_to)  # applications created from it still use the file
    receipt = doc.receipt
    db.delete(doc)
    db.flush()
    if not keep_file:
        try:
            object_storage.delete(request.app.state.settings, f"resumes/{receipt}.pdf")
        except Exception:
            log.info("library resume file could not be deleted")
    return {"message": "Résumé removed from the repository."}
