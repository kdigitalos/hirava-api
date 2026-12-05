"""Zero-copy talent intelligence: search a client's own candidate repository in place and rank it against a job.

Admins connect a source (PostgreSQL table, S3 bucket or an allowed server folder) with read-only credentials, which
are stored encrypted. Recruiters pick a job; Hirava narrows the records at the source, reads only those résumés,
scores them with the standard match engine and shows evidence. Results are not saved; every access is logged.
A candidate is copied into Hirava only when a recruiter adds that person to a job.
"""
import re
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from typing import Literal
from uuid import uuid4

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core.compatibility_routing import APIRouter
from app.core.security import require
from app.data.database import get_db
from app.modules.recruiting.pipeline_api import job
from app.modules.talent_sources.connectors import MAPPABLE, SourceError, connector, ident
from app.modules.talent_sources.matching import profile_text, rank, score
from app.modules.talent_sources.models import TalentSource, TalentSourceEvent
from app.modules.talent_sources.secrets import seal, unseal

router = APIRouter(prefix="/api/v1/rms/talent-sources", tags=["Zero-copy talent sources"])
admin = require("admin", module="rms")
staff = require("admin", "hr", "recruiter", module="rms")
Kind = Literal["postgres", "mysql", "s3", "gcs", "azure_blob", "folder", "rest_api"]
SQL = ("host", "port", "database", "username", "schema", "table", "sslmode", "ssl_ca_pem", "mapping")
INDEX = ("index_enabled", "index_retention_days")
CONFIG_KEYS = {"postgres": SQL, "mysql": SQL,
               "s3": ("bucket", "prefix", "region", "endpoint_url", "max_files", *INDEX),
               "gcs": ("bucket", "prefix", "max_files", *INDEX),
               "azure_blob": ("prefix", "max_files", *INDEX),
               "folder": ("path", "recursive", "max_files", *INDEX),
               "rest_api": ("base_url", "search_path", "method", "records_path", "params", "mapping", "document_path",
                            "document_text_path", "auth_type", "auth_header")}
SECRET_KEYS = {"postgres": ("password",), "mysql": ("password",), "s3": ("access_key_id", "secret_access_key"),
               "gcs": ("access_key_id", "secret_access_key"), "azure_blob": ("sas_url",), "folder": (),
               "rest_api": ("token", "username", "password")}
FILE_KINDS = ("s3", "gcs", "azure_blob", "folder")
API_PATH = re.compile(r"[A-Za-z0-9_.-]{1,120}")
PARAM_NAME = re.compile(r"[A-Za-z0-9_.\[\]-]{0,60}")


def now():
    return datetime.now(timezone.utc)


def log(db, user, action, source=None, **details):
    event = TalentSourceEvent(customer_id=user.customer_id, source_id=source.id if source else None,
        source_name=source.name if source else details.pop("source_name", ""), actor_id=user.id,
        actor_name=getattr(user, "name", "") or getattr(user, "email", ""), action=action,
        job_id=details.pop("job_id", None), purpose=details.pop("purpose", ""), record_refs=details.pop("record_refs", [])[:200],
        result_count=details.pop("result_count", 0), details=details)
    db.add(event)
    db.flush()


def payload(source, db=None):
    from app.modules.talent_sources.index import stats
    return {"id": source.id, "name": source.name, "kind": source.kind, "config": source.config or {},
            "has_secret": bool(source.secret), "status": source.status, "status_message": source.status_message,
            "checked_at": source.checked_at, "created_at": source.created_at, "updated_at": source.updated_at,
            "index": stats(db, source) if db is not None and source.kind in FILE_KINDS else None}


def owned(db, user, source_id, lock=False):
    query = select(TalentSource).where(TalentSource.customer_id == user.customer_id, TalentSource.id == source_id)
    source = db.scalar(query.with_for_update() if lock else query)
    if not source:
        raise HTTPException(404, "Talent source not found")
    return source


def clean_config(kind, config):
    config = {k: v for k, v in (config or {}).items() if k in CONFIG_KEYS[kind]}
    if kind in ("postgres", "mysql"):
        config["mapping"] = {k: str(v).strip() for k, v in (config.get("mapping") or {}).items() if k in MAPPABLE and str(v or "").strip()}
        for key in ("host", "database", "username", "table"):
            if not str(config.get(key) or "").strip():
                raise HTTPException(422, f"Enter the {key.replace('_', ' ')}.")
        # Table, schema and column names are checked here and quoted when queried; anything else is refused.
        ident(config["table"], "Table")
        if config.get("schema") or kind == "postgres":
            ident(config.get("schema") or "public", "Schema")
        for key, column in config["mapping"].items():
            ident(column, f"Column for {MAPPABLE[key]}")
        if config.get("sslmode") not in (None, "", "disable", "prefer", "require", "verify-ca", "verify-full"):
            raise HTTPException(422, "Choose a valid SSL mode.")
        pem = str(config.get("ssl_ca_pem") or "").strip()
        if pem and (not pem.startswith("-----BEGIN CERTIFICATE-----") or len(pem) > 200_000):
            raise HTTPException(422, "Paste the CA certificate in PEM format (it starts with -----BEGIN CERTIFICATE-----).")
    if kind in ("s3", "gcs") and not str(config.get("bucket") or "").strip():
        raise HTTPException(422, "Enter the bucket name.")
    if kind == "folder" and not str(config.get("path") or "").strip():
        raise HTTPException(422, "Enter the folder path.")
    if kind == "rest_api":
        if not str(config.get("base_url") or "").startswith("https://"):
            raise HTTPException(422, "Enter the API address; it must start with https://.")
        for key in ("search_path", "document_path"):
            value = str(config.get(key) or "")
            if value and (not value.startswith("/") or ".." in value or len(value) > 300):
                raise HTTPException(422, "API paths must start with / (for example /candidates/search).")
        if config.get("method") not in (None, "", "GET", "POST"):
            raise HTTPException(422, "The search method must be GET or POST.")
        if config.get("auth_type") not in (None, "", "none", "bearer", "header", "basic"):
            raise HTTPException(422, "Choose how Hirava signs in to the API.")
        header = str(config.get("auth_header") or "")
        if header and not re.fullmatch(r"[A-Za-z0-9-]{1,60}", header):
            raise HTTPException(422, "The key header name may contain only letters, digits and -.")
        config["mapping"] = {k: str(v).strip() for k, v in (config.get("mapping") or {}).items()
                             if k in MAPPABLE and API_PATH.fullmatch(str(v or "").strip())}
        config["params"] = {k: str(v).strip() for k, v in (config.get("params") or {}).items()
                            if k in ("skills", "min_experience", "max_experience", "location", "limit")
                            and PARAM_NAME.fullmatch(str(v or "").strip())}
    if "index_enabled" in config:
        config["index_enabled"] = bool(config["index_enabled"])
    if "index_retention_days" in config:
        try:
            config["index_retention_days"] = max(1, min(int(config["index_retention_days"]), 365))
        except (TypeError, ValueError):
            raise HTTPException(422, "Index retention must be a number of days (1-365).") from None
    return config


class SourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=120)
    kind: Kind
    config: dict = Field(default_factory=dict)
    secret: dict = Field(default_factory=dict)


class SourcePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(None, min_length=2, max_length=120)
    config: dict | None = None
    # Only the keys sent are replaced; leave a secret out to keep the saved one.
    secret: dict | None = None


@router.get("")
def list_sources(user=Depends(staff), db=Depends(get_db)):
    rows = db.scalars(select(TalentSource).where(TalentSource.customer_id == user.customer_id).order_by(TalentSource.created_at))
    return {"sources": [payload(s, db) for s in rows], "mappable": MAPPABLE}


@router.post("", status_code=201)
def create_source(body: SourceInput, request: Request, user=Depends(admin), db=Depends(get_db)):
    settings = request.app.state.settings
    secret = {k: v for k, v in body.secret.items() if k in SECRET_KEYS[body.kind]}
    source = TalentSource(customer_id=user.customer_id, name=body.name, kind=body.kind, config=clean_config(body.kind, body.config),
                          secret=seal(settings, secret), status="untested", created_by=user.id, updated_at=now())
    db.add(source)
    db.flush()
    log(db, user, "created", source, kind=body.kind)
    return payload(source, db)


@router.patch("/{source_id}")
def update_source(source_id: str, body: SourcePatch, request: Request, user=Depends(admin), db=Depends(get_db)):
    source = owned(db, user, source_id, lock=True)
    if body.name is not None:
        source.name = body.name
    if body.config is not None:
        source.config = clean_config(source.kind, {**(source.config or {}), **body.config})
    if body.secret:
        settings = request.app.state.settings
        merged = {**unseal(settings, source.secret), **{k: v for k, v in body.secret.items() if k in SECRET_KEYS[source.kind]}}
        source.secret = seal(settings, merged)
    source.status, source.status_message, source.updated_at = "untested", None, now()
    db.flush()
    log(db, user, "updated", source)
    return payload(source, db)


@router.delete("/{source_id}")
def delete_source(source_id: str, user=Depends(admin), db=Depends(get_db)):
    from app.modules.talent_sources.index import clear
    source = owned(db, user, source_id, lock=True)
    removed = clear(db, source)
    log(db, user, "deleted", source, index_entries_removed=removed)
    db.delete(source)
    db.flush()
    return {"message": "Source disconnected. Its saved credentials and any index were deleted; the activity log is kept."}


@router.post("/{source_id}/index")
def build_index(source_id: str, request: Request, user=Depends(admin), db=Depends(get_db)):
    """Build or refresh the derived index: unchanged files are skipped, changed and new files are read once, and
    entries for files no longer in the source are removed."""
    from app.modules.talent_sources.connectors import MAX_DOC_BYTES, document_text
    from app.modules.talent_sources.index import SourceIndex, stats
    source = owned(db, user, source_id, lock=True)
    if source.kind not in FILE_KINDS:
        raise HTTPException(409, "Only file sources (folders and cloud storage) use an index; databases and APIs are filtered at the source.")
    settings = request.app.state.settings
    read = unchanged = 0
    try:
        made = connector(source, settings, unseal(settings, source.secret))
        index = SourceIndex(db, source, settings)
        for ref, size, stamp in made.listing():
            if size > MAX_DOC_BYTES:
                continue
            fingerprint = f"{size}:{stamp}"
            if index.get(ref, fingerprint) is not None:
                unchanged += 1
                continue
            index.put(ref, fingerprint, document_text(ref, made.read(ref)))
            read += 1
        removed = index.drop_missing()
    except SourceError as error:
        raise HTTPException(502, str(error)) from None
    source.config = {**(source.config or {}), "index_enabled": True}
    db.flush()
    log(db, user, "indexed", source, result_count=read, unchanged=unchanged, removed=removed)
    return {"message": f"Index ready: {read} file(s) read, {unchanged} unchanged, {removed} removed.",
            "read": read, "unchanged": unchanged, "removed": removed, "index": stats(db, source)}


@router.delete("/{source_id}/index")
def delete_index(source_id: str, user=Depends(admin), db=Depends(get_db)):
    from app.modules.talent_sources.index import clear
    source = owned(db, user, source_id, lock=True)
    removed = clear(db, source)
    source.config = {**(source.config or {}), "index_enabled": False}
    db.flush()
    log(db, user, "index_deleted", source, result_count=removed)
    return {"message": f"Index deleted ({removed} entries). Searches will read the files directly.", "removed": removed}


@router.post("/{source_id}/test")
def test_source(source_id: str, request: Request, user=Depends(admin), db=Depends(get_db)):
    source = owned(db, user, source_id, lock=True)
    settings = request.app.state.settings
    try:
        info = connector(source, settings, unseal(settings, source.secret)).test()
        source.status, source.status_message = "ok", info["message"]
    except SourceError as error:
        info, source.status, source.status_message = {"message": str(error)}, "failed", str(error)[:500]
    source.checked_at = now()
    db.flush()
    log(db, user, "tested", source, ok=source.status == "ok")
    return {**info, "ok": source.status == "ok", "source": payload(source, db)}


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    job_id: int = Field(gt=0)
    source_ids: list[str] = Field(min_length=1, max_length=10)
    min_experience: float | None = Field(None, ge=0, le=60)
    max_experience: float | None = Field(None, ge=0, le=60)
    location: str | None = Field(None, max_length=100)
    # How many records each source may return after its own filtering (Stage A), and how many to show.
    per_source: int = Field(200, ge=1, le=1000)
    top: int = Field(50, ge=1, le=200)
    mandatory_gate: bool = True
    purpose: str = Field("Shortlisting for an open job", max_length=300)
    # Share of each part of the match for this search (skills, requirements = job-description fit, experience,
    # location, notice, compensation). Leave out to use the standard shares.
    weights: dict[str, int] | None = None


def within(result, filters):
    years = result.get("experience_years")
    if years is not None and filters.get("min_experience") is not None and years < filters["min_experience"]:
        return False
    if years is not None and filters.get("max_experience") is not None and years > filters["max_experience"]:
        return False
    place = (result.get("location") or "").lower()
    return not (place and filters.get("location") and filters["location"].lower() not in place)


@router.post("/search")
def search(body: SearchInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    from app.agents.applicant_match import job_skills
    settings = request.app.state.settings
    parent = job(db, user, body.job_id)
    skills = job_skills(parent)
    if body.min_experience is not None and body.max_experience is not None and body.min_experience > body.max_experience:
        raise HTTPException(422, "Minimum experience is more than the maximum.")
    filters = {"min_experience": body.min_experience, "max_experience": body.max_experience, "location": body.location or None}
    from app.agents.applicant_match import WEIGHTS
    from app.modules.talent_sources.semantic import Comparator
    weights = None
    if body.weights:
        if set(body.weights) - set(WEIGHTS) or any(v < 0 or v > 100 for v in body.weights.values()):
            raise HTTPException(422, "Weights must be between 0 and 100 for: " + ", ".join(WEIGHTS))
        weights = {**WEIGHTS, **body.weights}
        if not any(weights.values()):
            raise HTTPException(422, "At least one weight must be above 0.")
    errors, searched, batches = [], 0, []
    for source_id in dict.fromkeys(body.source_ids):
        source = owned(db, user, source_id)
        try:
            records = connector(source, settings, unseal(settings, source.secret), db=db).search(skills, filters, body.per_source)
        except SourceError as error:
            errors.append({"source_id": source.id, "source_name": source.name, "message": str(error)})
            log(db, user, "searched", source, job_id=body.job_id, purpose=body.purpose, failed=str(error)[:300])
            continue
        searched += len(records)
        batches.append((source, records))
    # The job-description fit compares each résumé with the job, weighting terms by how distinctive they are among
    # everything retrieved for this search.
    comparator = Comparator(parent, skills, [profile_text(r) for _, rs in batches for r in rs])
    results = []
    for source, records in batches:
        scored = [score(parent, record, source, body.mandatory_gate, comparator, weights) for record in records]
        # Files cannot be filtered before they are read, so apply the experience and location filters to what the
        # résumé says (a database source already applied them in its query; this keeps both consistent).
        scored = [r for r in scored if within(r, filters)]
        results.extend(scored)
        log(db, user, "searched", source, job_id=body.job_id, purpose=body.purpose, record_refs=[r["ref"] for r in scored],
            result_count=len(scored), filters={k: v for k, v in filters.items() if v is not None}, skills=skills[:20],
            **({"weights": weights} if weights else {}))
    ranked = rank(results, body.mandatory_gate)[: body.top]
    return {"job": {"id": body.job_id, "title": parent.title, "skills": skills}, "searched": searched, "results": ranked,
            "weights": weights or WEIGHTS,
            "errors": errors, "stored": False,
            "notice": "Results are computed from the client's sources and are not saved. Scores support, not replace, the recruiter's decision."}


def fetch(db, user, request, source_id, ref):
    source = owned(db, user, source_id)
    settings = request.app.state.settings
    try:
        record, content, file_name = connector(source, settings, unseal(settings, source.secret)).document(ref)
    except SourceError as error:
        raise HTTPException(502, str(error)) from None
    return source, record, content, file_name


@router.get("/{source_id}/document")
def document(source_id: str, request: Request, ref: str = Query(min_length=1, max_length=1000), download: bool = False,
             job_id: int | None = Query(None, gt=0), user=Depends(staff), db=Depends(get_db)):
    """Read one résumé on demand: the file itself when the source holds files, otherwise its text."""
    source, record, content, file_name = fetch(db, user, request, source_id, ref)
    log(db, user, "downloaded" if download and content else "viewed", source, job_id=job_id, record_refs=[ref], result_count=1)
    if content and download:
        media = "application/pdf" if file_name.lower().endswith(".pdf") else "application/octet-stream"
        safe = re.sub(r"[^\w.-]", "_", file_name)[:150] or "resume"
        return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{safe}"', "Cache-Control": "no-store"})
    return {"ref": ref, "source_name": source.name, "file_name": file_name, "text": record.get("text") or "",
            "has_file": bool(content), "checked_at": now().isoformat()}


class AddInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    ref: str = Field(min_length=1, max_length=1000)
    job_id: int = Field(gt=0)
    email: str | None = Field(None, max_length=320)


@router.post("/{source_id}/add-to-job", status_code=201)
def add_to_job(source_id: str, body: AddInput, request: Request, user=Depends(staff), db=Depends(get_db)):
    """The one point where a candidate is copied into Hirava: the recruiter chose this person for this job."""
    from app.core import object_storage
    from app.modules.recruiting.public_intake import field, pipeline_table
    from app.modules.talent_sources.matching import as_row, guess
    parent = job(db, user, body.job_id, lock=True)
    if parent.status != "published":
        raise HTTPException(409, "Only published jobs can receive candidates.")
    source, record, content, file_name = fetch(db, user, request, source_id, body.ref)
    details = guess(record.get("text"))
    fields = as_row(record, details)["object"]
    values = {f["name"]: f["value"] for f in fields}
    email = (body.email or values.get("email") or "").strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "This record has no email address. Enter the candidate's email to add them.")
    table = pipeline_table(db)
    for existing in db.execute(select(table.c.object).where(table.c.job_opening_id == body.job_id)).scalars():
        if isinstance(existing, list) and any(isinstance(f, dict) and f.get("name") == "email" and str(f.get("value", "")).lower() == email for f in existing):
            raise HTTPException(409, "This person has already applied for that job.")
    labels = {"firstName": "First name", "lastName": "Last name", "mobile": "Phone", "totalExperience": "Total experience (years)",
              "currentLocation": "Current location", "noticePeriod": "Notice period", "currentCTC": "Current CTC",
              "expectedCTC": "Expected CTC", "currentJobTitle": "Current job title"}
    stored = [field(k, labels[k], values[k]) for k in labels if values.get(k)]
    stored.append(field("email", "Email", email, "email"))
    listed = record.get("skills") or ", ".join(details.get("skills") or [])
    if listed:
        stored.append(field("skills", "Key skills", listed if isinstance(listed, str) else ", ".join(listed)))
    if content and file_name.lower().endswith(".pdf") and request.app.state.settings.aws_bucket_name:
        receipt = uuid4().hex
        object_storage.upload(request.app.state.settings, f"resumes/{receipt}.pdf", BytesIO(content))
        stored.append({**field("resume", "Resume", f"/api/v1/careers/resumes/{receipt}", "file"), "fileName": file_name})
    stored.append(field("source", "Source", f"Talent source: {source.name}"))
    stamp = now()
    row = db.execute(table.insert().values(job_opening_id=body.job_id, object=stored, questions={}, status="", contacted="Not contacted",
        updated_by=user.id, created_at=stamp, updated_at=stamp).returning(table)).mappings().one()
    from app.agents.tracking import activity
    activity(db, user.customer_id, user.id, "application_created", row["id"], body.job_id, after="Unassessed")
    log(db, user, "added_to_job", source, job_id=body.job_id, record_refs=[body.ref], result_count=1,
        candidate_id=row["id"], content_sha256=sha256(content).hexdigest() if content else None)
    return {"message": f"Added to {parent.title}.", "candidate_id": row["id"], "job_id": body.job_id,
            "profile_path": f"/RMS/candidates/{body.job_id}/{row['id']}"}


@router.get("/activity")
def activity_log(source_id: str | None = Query(None, max_length=36), limit: int = Query(100, ge=1, le=500),
                 user=Depends(admin), db=Depends(get_db)):
    query = select(TalentSourceEvent).where(TalentSourceEvent.customer_id == user.customer_id)
    if source_id:
        query = query.where(TalentSourceEvent.source_id == source_id)
    rows = db.scalars(query.order_by(TalentSourceEvent.created_at.desc()).limit(limit))
    return {"events": [{"id": e.id, "at": e.created_at, "action": e.action, "source_id": e.source_id, "source_name": e.source_name,
                        "actor": e.actor_name, "job_id": e.job_id, "purpose": e.purpose, "records": len(e.record_refs or []),
                        "record_refs": (e.record_refs or [])[:20], "result_count": e.result_count, "details": e.details} for e in rows]}
