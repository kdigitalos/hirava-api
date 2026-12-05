"""Interview rounds configured per job.

A job stores its rounds in job_details["interview_rounds"] as [{"type": ..., "name": ...}].
Jobs created before this feature have none; they keep the classic four stages so nothing changes for them.
"""
from app.modules.recruiting.schemas import AI_ROUND_TYPES, MAX_INTERVIEW_ROUNDS

ROUND_LABELS = {
    "ai_video": "AI interview (video)", "ai_audio": "AI interview (audio)", "face_to_face": "Face to face",
    "tr1": "TR1 · Technical round 1", "tr2": "TR2 · Technical round 2", "video": "Video call",
    "voice": "Voice call", "whatsapp": "WhatsApp call", "telephonic": "Telephonic",
}
CLASSIC_ROUNDS = [
    {"type": "telephonic", "name": "Telephonic screening"}, {"type": "video", "name": "Technical interview"},
    {"type": "face_to_face", "name": "HR round"}, {"type": "face_to_face", "name": "Hiring decision"},
]


def job_rounds(details):
    """Rounds for a job, each with level, type, name, label and whether it is an AI round."""
    stored = (details or {}).get("interview_rounds") or []
    rounds = stored[:MAX_INTERVIEW_ROUNDS] if stored else CLASSIC_ROUNDS
    return [{"level": index + 1, "type": item.get("type", "video"), "name": item.get("name") or "",
             "label": ROUND_LABELS.get(item.get("type"), "Interview"), "ai": item.get("type") in AI_ROUND_TYPES,
             "configured": bool(stored)} for index, item in enumerate(rounds)]


def round_count(details):
    return len(job_rounds(details))
