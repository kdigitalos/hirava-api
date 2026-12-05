"""Camera recordings for AI video interviews.

The candidate's browser records the AI interview (camera + microphone) and uploads it once at the end,
using the same private interview link. Staff play it back from the interview page. Recordings live in
private S3 storage under the interview session; nothing is public and no AI decision is made from them.
"""
import io

from fastapi import Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.agents.models import VoiceInterview
from app.agents.recruiter_tools import staff
from app.agents.voice import public_row, validate_parent
from app.core import object_storage
from app.core.compatibility_routing import APIRouter, CompatibilityRoute
from app.data.database import get_db

MAX_RECORDING_BYTES = 150 * 1024 * 1024   # about 15 minutes of 720p WebM
FORMATS = {"video/webm": ".webm", "video/mp4": ".mp4"}


class RecordingRoute(CompatibilityRoute):
    max_body_bytes = MAX_RECORDING_BYTES


router = APIRouter(prefix="/api/voice-interview", tags=["AI interview recordings"], route_class=RecordingRoute)


def storage_key(session_id, extension):
    return f"voice-interviews/{session_id}/recording{extension}"


def video_format(content_type, data):
    """Accept only real WebM (EBML header) or MP4 (ftyp box) uploads."""
    kind = (content_type or "").split(";")[0].strip().lower()
    if kind == "video/webm" and data[:4] == b"\x1a\x45\xdf\xa3":
        return kind
    if kind == "video/mp4" and data[4:8] == b"ftyp":
        return kind
    raise HTTPException(415, "Upload a WebM or MP4 video recording.")


def find_recording(settings, session_id):
    """Return (key, content_type, size) for a stored recording, or None."""
    object_storage.require_bucket(settings)
    client = object_storage.s3_client(settings)
    for kind, extension in FORMATS.items():
        key = storage_key(session_id, extension)
        try:
            head = client.head_object(Bucket=settings.aws_bucket_name, Key=object_storage.object_key(settings, key))
            return key, kind, head.get("ContentLength", 0)
        except Exception:
            continue
    return None


@router.post("/public/recording")
async def upload_recording(request: Request, x_interview_token: str | None = Header(None),
                           content_type: str | None = Header(None), db=Depends(get_db)):
    data = await request.body()
    if not data:
        raise HTTPException(422, "The recording is empty.")
    if len(data) > MAX_RECORDING_BYTES:
        raise HTTPException(413, "The recording is too large.")
    kind = video_format(content_type, data)
    row = public_row(db, x_interview_token)
    if not row.consent_at:
        raise HTTPException(409, "Recording needs the candidate's consent first.")
    if row.status not in ("active", "completed"):
        raise HTTPException(409, "This interview is not in progress.")
    settings = request.app.state.settings
    from starlette.concurrency import run_in_threadpool
    await run_in_threadpool(object_storage.upload, settings, storage_key(row.id, FORMATS[kind]), io.BytesIO(data))
    return {"saved": True, "bytes": len(data)}


def staff_session(db, user, session_id):
    row = db.scalar(select(VoiceInterview).where(VoiceInterview.id == session_id,
                                                 VoiceInterview.customer_id == user.customer_id))
    if not row:
        raise HTTPException(404, "AI interview not found.")
    validate_parent(db, row)
    return row


@router.get("/sessions/{session_id}/recording/status")
def recording_status(session_id: str, request: Request, user=Depends(staff), db=Depends(get_db)):
    row = staff_session(db, user, session_id)
    try:
        found = find_recording(request.app.state.settings, row.id)
    except HTTPException:
        return {"available": False, "reason": "storage"}
    return {"available": bool(found), "bytes": found[2] if found else 0}


@router.get("/sessions/{session_id}/recording")
def play_recording(session_id: str, request: Request, user=Depends(staff), db=Depends(get_db)):
    row = staff_session(db, user, session_id)
    settings = request.app.state.settings
    found = find_recording(settings, row.id)
    if not found:
        raise HTTPException(404, "No recording was uploaded for this interview.")
    key, kind, size = found
    body = object_storage.download(settings, key)
    return StreamingResponse(body.iter_chunks(1024 * 256), media_type=kind,
                             headers={"Cache-Control": "private, no-store", "Content-Length": str(size)})
