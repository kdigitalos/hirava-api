import hashlib
import time
from datetime import date, datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app.core.access import ASSIGNABLE, has_role, roles_of
from app.core.routing import APIRouter
from fastapi import Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.models import Acknowledgement, AuditEvent, Document, Notification, OutboxEvent, Policy, User
from app.core.schemas import Login, PolicyCreate, UserCreate, UserRolesUpdate, UserUpdate, EmployeeLinkUpdate
from app.core.security import current_user, hash_password, issue_token, require, verify_password
from app.core.service import audit, find, rows, view
from app.data.database import get_db, utcnow

router = APIRouter(tags=["core"])


@router.post("/auth/login")
def login(body: Login, request: Request, db: Session = Depends(get_db)):
    settings = request.app.state.settings
    if settings.auth_mode != "local":
        raise HTTPException(404, "Use your Auth0 login flow")
    # Local development protection; deployed login is delegated to Auth0.
    host = request.client.host if request.client else "unknown"
    now = time.monotonic()
    with request.app.state.login_lock:
        attempts = request.app.state.login_attempts
        recent = [instant for instant in attempts.get(host, []) if instant > now - 60]
        if len(recent) >= 10:
            raise HTTPException(429, "Too many attempts; retry in one minute")
        attempts[host] = recent + [now]
    user = db.scalar(select(User).where(User.customer_id == settings.customer_id, User.email == str(body.email).lower()).with_for_update())
    if user and user.locked_until and user.locked_until.replace(tzinfo=timezone.utc) > utcnow():
        raise HTTPException(401, "Invalid credentials")
    valid = verify_password(body.password, user.password_hash if user else None)
    if not user or not user.active or not valid:
        if user:
            user.failed_logins += 1
            if user.failed_logins >= 5:
                user.locked_until = utcnow() + timedelta(minutes=5)
            db.commit()  # Failure counters must survive the HTTP exception.
        raise HTTPException(401, "Invalid credentials")
    user.failed_logins = 0
    user.locked_until = None
    audit(db, user, "auth.login", user, request)
    return {"access_token": issue_token(user, settings), "token_type": "bearer", "expires_in": settings.token_minutes * 60}


@router.get("/auth/me")
def me(user=Depends(current_user)):
    return {**view(user), "roles": sorted(roles_of(user))}


@router.post("/auth/logout", status_code=204)
def logout(request: Request, user=Depends(current_user), db: Session = Depends(get_db)):
    if request.app.state.settings.auth_mode != "local":
        raise HTTPException(409, "Use Auth0 logout; deactivate a user to revoke application access")
    user.token_version += 1
    audit(db, user, "auth.logout_all_local_sessions", user, request)


@router.post("/users", status_code=201)
def create_user(body: UserCreate, request: Request, user=Depends(require("admin")), db: Session = Depends(get_db)):
    local = request.app.state.settings.auth_mode == "local"
    if local and body.password is None:
        raise HTTPException(422, "A local user requires a password")
    if local and body.auth_subject:
        raise HTTPException(422, "Local accounts cannot use an Auth0 subject")
    if not local and (not body.auth_subject or body.password):
        raise HTTPException(422, "Auth0 users require auth_subject and no local password")
    record = User(customer_id=user.customer_id, email=str(body.email).lower(), name=body.name,
                  role=body.role, password_hash=hash_password(body.password) if local else None,
                  auth_subject=body.auth_subject)
    db.add(record)
    audit(db, user, "user.created", record, request)
    return view(record)


@router.get("/users")
def list_users(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
               user=Depends(require("admin")), db: Session = Depends(get_db)):
    return [view(row) for row in rows(db, User, user.customer_id, offset, limit)]


@router.patch("/users/{record_id}")
def update_user(record_id: str, body: UserUpdate, request: Request,
                user=Depends(require("admin")), db: Session = Depends(get_db)):
    record = find(db, User, record_id, user.customer_id, lock=True)
    if record.id == user.id:
        raise HTTPException(409, "Cannot deactivate your own administrator account")
    record.active = body.active
    record.token_version += 1
    audit(db, user, "user.access_changed", record, request)
    return view(record)


@router.put("/users/{record_id}/roles")
def update_user_roles(record_id: str, body: UserRolesUpdate, request: Request,
                      user=Depends(require("admin")), db: Session = Depends(get_db)):
    record = find(db, User, record_id, user.customer_id, lock=True)
    if record.id == user.id:
        raise HTTPException(409, "Another administrator must change your roles")
    if record.version != body.expected_version:
        raise HTTPException(409, "Account changed; reload before editing roles")
    if record.role == "candidate" and body.extra_roles:
        raise HTTPException(422, "Candidate accounts cannot hold staff roles")
    previous = list(record.extra_roles or [])
    # The primary role is never repeated; order follows the assignable list for stable display.
    record.extra_roles = [role for role in ASSIGNABLE if role in body.extra_roles and role != record.role]
    if record.extra_roles != previous:
        record.token_version += 1
        audit(db, user, "user.roles_changed", record, request, previous=previous, extra_roles=record.extra_roles)
    return view(record)


@router.get("/configuration")
def configuration(request: Request, user=Depends(current_user)):
    settings = request.app.state.settings
    return {"customer_id": user.customer_id, "modules": {"rms": settings.rms_enabled, "hrms": settings.hrms_enabled},
            "auth_mode": settings.auth_mode, "ai_enabled": False, "external_writes_enabled": False}


@router.get("/users/{record_id}/employee-link")
def get_employee_link(record_id: str, request: Request, user=Depends(require("admin", module="hrms")), db: Session = Depends(get_db)):
    from app.core.employee_access import employee_link
    account = find(db, User, record_id, user.customer_id)
    linked = employee_link(db, account)
    return {"employee": dict(linked) if linked else None, "version": account.version}


@router.put("/users/{record_id}/employee-link")
def put_employee_link(record_id: str, body: EmployeeLinkUpdate, request: Request,
                      user=Depends(require("admin", module="hrms")), db: Session = Depends(get_db)):
    from app.core.employee_access import employee_link, set_employee_link
    account = find(db, User, record_id, user.customer_id, lock=True)
    if account.version != body.expected_version:
        raise HTTPException(409, "Account changed; reload before updating the employee link")
    if account.role == "candidate" and body.employee_id:
        raise HTTPException(409, "Candidate accounts cannot receive employee access")
    before = employee_link(db, account)
    linked = set_employee_link(db, account, body.employee_id)
    account.version += 1
    account.token_version += 1
    audit(db, user, "user.employee_link_changed", account, request,
          previous_employee_id=before['id'] if before else None, employee_id=body.employee_id)
    return {"employee": dict(linked) if linked else None, "version": account.version}


@router.get("/audit")
def list_audit(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
               action: str = Query("", max_length=100), actor_id: str = Query("", max_length=36),
               since: date | None = None, until: date | None = None,
               user=Depends(require("admin")), db: Session = Depends(get_db)):
    conditions = []
    if action.strip():
        conditions.append(AuditEvent.action.startswith(action.strip(), autoescape=True))
    if actor_id:
        conditions.append(AuditEvent.actor_id == actor_id)
    if since:
        conditions.append(AuditEvent.created_at >= datetime.combine(since, clock_time.min, tzinfo=timezone.utc))
    if until:
        conditions.append(AuditEvent.created_at < datetime.combine(until + timedelta(days=1), clock_time.min, tzinfo=timezone.utc))
    events = rows(db, AuditEvent, user.customer_id, offset, limit, *conditions)
    names = {row.id: row.name for row in db.scalars(select(User).where(User.id.in_({e.actor_id for e in events if e.actor_id})))}
    return [{**view(row), "actor_name": names.get(row.actor_id)} for row in events]


@router.get("/outbox")
def outbox(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
           user=Depends(require("admin")), db: Session = Depends(get_db)):
    return [view(row) for row in rows(db, OutboxEvent, user.customer_id, offset, limit)]


@router.post("/outbox/{record_id}/retry")
def retry_event(record_id: str, request: Request, user=Depends(require("admin")), db: Session = Depends(get_db)):
    record = find(db, OutboxEvent, record_id, user.customer_id, lock=True)
    if record.status != "failed":
        raise HTTPException(409, "Only failed events can be retried")
    record.status, record.attempts, record.last_error = "pending", 0, None
    audit(db, user, "outbox.retry_requested", record, request)
    return view(record)


@router.get("/notifications")
def notifications(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                  user=Depends(current_user), db: Session = Depends(get_db)):
    return [view(row) for row in rows(db, Notification, user.customer_id, offset, limit, Notification.user_id == user.id)]


@router.get("/notification-inbox")
def notification_inbox(user=Depends(current_user), db: Session = Depends(get_db)):
    from sqlalchemy import func
    owned = (Notification.customer_id == user.customer_id, Notification.user_id == user.id)
    records = db.execute(select(Notification, OutboxEvent.payload).join(
        OutboxEvent, Notification.event_id == OutboxEvent.id).where(*owned)
        .order_by(Notification.created_at.desc(), Notification.id).limit(50)).all()
    unread = db.scalar(select(func.count()).select_from(Notification).where(*owned, Notification.read.is_(False)))
    return {"items": [{**view(record), "href": payload.get("href")} for record, payload in records],
            "unread_count": unread}


@router.post("/notifications/{record_id}/read")
def read_notification(record_id: str, user=Depends(current_user), db: Session = Depends(get_db)):
    record = find(db, Notification, record_id, user.customer_id)
    if record.user_id != user.id:
        raise HTTPException(404, "Record not found")
    record.read = True
    return view(record)


@router.post("/policies", status_code=201)
def create_policy(body: PolicyCreate, request: Request, user=Depends(require("hr")), db: Session = Depends(get_db)):
    record = Policy(customer_id=user.customer_id, **body.model_dump())
    db.add(record)
    audit(db, user, "policy.published", record, request)
    return view(record)


@router.get("/policies")
def policies(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
             user=Depends(require("hr", "manager", "employee", "recruiter", "interviewer")), db: Session = Depends(get_db)):
    return [view(row) for row in rows(db, Policy, user.customer_id, offset, limit)]


@router.post("/policies/{record_id}/acknowledge")
def acknowledge(record_id: str, request: Request,
                user=Depends(require("hr", "manager", "employee", "recruiter", "interviewer")), db: Session = Depends(get_db)):
    record = find(db, Policy, record_id, user.customer_id)
    existing = db.scalar(select(Acknowledgement).where(Acknowledgement.policy_id == record.id,
                         Acknowledgement.user_id == user.id, Acknowledgement.revision == record.revision))
    if existing:
        return view(existing)
    acknowledgement = Acknowledgement(customer_id=user.customer_id, policy_id=record.id, user_id=user.id, revision=record.revision)
    db.add(acknowledgement)
    audit(db, user, "policy.acknowledged", acknowledgement, request)
    return view(acknowledgement)


def document_access(record, user, settings):
    if not getattr(settings, f"{record.domain}_enabled"):
        raise HTTPException(403, "Module disabled")
    allowed = {"rms": {"admin", "recruiter"}, "hrms": {"admin", "hr"}}
    if record.domain == "hrms" and record.owner_id == user.id:
        return
    if not has_role(user, *allowed[record.domain]):
        raise HTTPException(404, "Document not found")


@router.post("/documents", status_code=201)
def upload_document(request: Request, domain: str = Query(pattern="^(rms|hrms)$"), file: UploadFile = File(...),
                    user=Depends(current_user), db: Session = Depends(get_db)):
    from io import BytesIO
    from app.core import object_storage
    settings = request.app.state.settings
    record = Document(customer_id=user.customer_id, owner_id=user.id, domain=domain,
                      filename=Path(file.filename or "document").name[:255], storage_key=str(uuid4()), size=0, sha256="")
    document_access(record, user, settings)
    try:
        object_storage.require_bucket(settings)
        content = file.file.read(settings.max_upload_bytes + 1)
        if len(content) > settings.max_upload_bytes:
            raise HTTPException(413, "Document is too large")
        record.size = len(content)
        record.sha256 = hashlib.sha256(content).hexdigest()
        object_storage.upload(settings, record.storage_key, BytesIO(content))
        try:
            db.add(record)
            audit(db, user, "document.uploaded", record, request)
            db.commit()
        except Exception:
            db.rollback()
            from app.workers.imported_storage_cleanup import queue_delete
            queue_delete(db, user.customer_id, object_storage.object_key(settings, record.storage_key))
            db.commit()
            raise
    finally:
        file.file.close()
    return view(record)


@router.get("/documents/{record_id}")
def download_document(record_id: str, request: Request, user=Depends(current_user), db: Session = Depends(get_db)):
    record = find(db, Document, record_id, user.customer_id)
    settings = request.app.state.settings
    document_access(record, user, settings)
    from app.core.object_storage import download
    from urllib.parse import quote
    content = download(settings, record.storage_key)
    def chunks():
        try:
            yield from content.iter_chunks(chunk_size=65536)
        finally:
            content.close()
    audit(db, user, "document.downloaded", record, request)
    return StreamingResponse(chunks(), media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(record.filename)}",
                 "Cache-Control": "no-store"})
