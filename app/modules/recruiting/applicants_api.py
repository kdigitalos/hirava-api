"""Per-job applicants: ranked list with explainable match, and one applicant's match detail."""
from collections import Counter
from typing import Literal

from fastapi import Depends, HTTPException, Query
from sqlalchemy import select

from app.agents.applicant_match import evaluate, vocabulary_for
from app.agents.application import digest, serialized
from app.agents.models import ScreeningJob
from app.core.routing import APIRouter
from app.core.security import require
from app.data.database import get_db
from app.modules.recruiting.pipeline_api import job as scoped_job
from app.modules.recruiting.public_intake import pipeline_table

router = APIRouter(prefix="/rms/jobs", tags=["Applicants"])
read = require("hr", "recruiter", module="rms")
POOL_LIMIT = 2000
MATCHED_AT = 70


def stage(row):
    return (row["status"] or "Unassessed").strip() or "Unassessed"


def latest_results(db, customer_id, rows, job):
    """Latest screening per candidate; results computed from an older profile or job description are ignored."""
    ids = [row["id"] for row in rows]
    latest = {}
    if ids:
        for record in db.scalars(select(ScreeningJob).where(ScreeningJob.customer_id == customer_id, ScreeningJob.candidate_id.in_(ids))
                                 .order_by(ScreeningJob.created_at.desc(), ScreeningJob.id.desc())):
            latest.setdefault(record.candidate_id, record)
    fresh = {}
    for row in rows:
        record = latest.get(row["id"])
        if record is not None:
            view = serialized(record, digest([row["job_opening_id"], row["object"], job.description]))
            fresh[row["id"]] = view if view["result"] and view["status"] in ("needs_review", "insufficient_evidence") else None
    return fresh


def summary(row, match):
    facts = match["facts"]
    return {"id": row["id"], "name": facts["name"], "title": facts["title"], "email": facts["email"],
            "stage": stage(row), "score": match["score"], "label": match["label"],
            "skills": match["skills"][:6], "experience_years": facts["experience_years"],
            "location": facts["location"], "notice_days": facts["notice_days"], "applied_at": row["created_at"],
            "ai_assessed": match["ai_assessed"]}


def job_header(alias, job):
    details = job.job_details or {}
    return {"alias": alias, "id": job.id, "title": job.title, "status": job.status, "location": details.get("location"),
            "experience_years": details.get("experience_years"), "salary_min": details.get("salary_min"),
            "salary_max": details.get("salary_max"), "currency": details.get("currency"),
            "notice_period": details.get("notice_period"), "created_at": job.created_at}


def evaluated(db, user, alias):
    job = scoped_job(db, user, alias)
    table = pipeline_table(db)
    rows = db.execute(select(table).where(table.c.job_opening_id == alias)
                      .order_by(table.c.created_at.desc(), table.c.id.desc()).limit(POOL_LIMIT + 1)).mappings().all()
    truncated = len(rows) > POOL_LIMIT
    rows = rows[:POOL_LIMIT]
    results = latest_results(db, user.customer_id, rows, job)
    vocabulary = vocabulary_for(rows)
    pairs = [(row, evaluate(job, row, (results.get(row["id"]) or {}).get("result"), vocabulary)) for row in rows]
    return job, pairs, results, truncated


@router.get("/{alias}/applicants")
def applicants(alias: int, tab: Literal["all", "matched", "shortlisted", "on_hold", "rejected"] = "all",
               q: str = Query("", max_length=100), min_score: int | None = Query(None, ge=0, le=100),
               min_experience: float | None = Query(None, ge=0, le=60), max_experience: float | None = Query(None, ge=0, le=60),
               location: str = Query("", max_length=100), max_notice: int | None = Query(None, ge=0, le=365),
               sort: Literal["match", "recent", "name", "experience"] = "match",
               offset: int = Query(0, ge=0), limit: int = Query(10, ge=1, le=100), user=Depends(read), db=Depends(get_db)):
    job, pairs, _, truncated = evaluated(db, user, alias)
    stages = Counter(stage(row) for row, _ in pairs)
    tabs = {"all": lambda r, m: True, "matched": lambda r, m: (m["score"] or 0) >= MATCHED_AT,
            "shortlisted": lambda r, m: stage(r) == "Shortlisted", "on_hold": lambda r, m: stage(r) == "On hold",
            "rejected": lambda r, m: stage(r) == "Rejected"}
    tab_counts = {key: sum(1 for r, m in pairs if test(r, m)) for key, test in tabs.items()}
    needle = q.strip().casefold()

    def keep(row, match):
        facts = match["facts"]
        if not tabs[tab](row, match):
            return False
        if needle and not any(needle in str(v).casefold() for v in (facts["name"], facts["email"], facts["title"], facts["skills_text"], facts["location"])):
            return False
        if min_score is not None and (match["score"] is None or match["score"] < min_score):
            return False
        exp = facts["experience_years"]
        if min_experience is not None and (exp is None or exp < min_experience) or max_experience is not None and (exp is None or exp > max_experience):
            return False
        if location.strip() and location.strip().casefold() not in facts["location"].casefold():
            return False
        return max_notice is None or facts["notice_days"] is not None and facts["notice_days"] <= max_notice

    chosen = [(r, m) for r, m in pairs if keep(r, m)]
    order = {"match": lambda p: (p[1]["score"] is None, -(p[1]["score"] or 0), -p[0]["id"]),
             "recent": lambda p: -p[0]["id"], "name": lambda p: p[1]["facts"]["name"].casefold(),
             "experience": lambda p: (p[1]["facts"]["experience_years"] is None, -(p[1]["facts"]["experience_years"] or 0))}
    chosen.sort(key=order[sort])
    locations = sorted({m["facts"]["location"] for _, m in pairs if m["facts"]["location"]}, key=str.casefold)
    return {"job": job_header(alias, job),
            "counts": {"applicants": len(pairs), "shortlisted": stages["Shortlisted"], "on_hold": stages["On hold"],
                       "interviewed": stages["Interviewed"], "offered": stages["Offered"] + stages["Hired"], "rejected": stages["Rejected"]},
            "tabs": tab_counts, "total": len(chosen), "pool_truncated": truncated, "matched_at": MATCHED_AT,
            "locations": locations[:50], "items": [summary(r, m) for r, m in chosen[offset:offset + limit]]}


@router.get("/{alias}/applicants/{candidate_id}")
def applicant(alias: int, candidate_id: int, user=Depends(read), db=Depends(get_db)):
    job = scoped_job(db, user, alias)
    table = pipeline_table(db)
    pool = db.execute(select(table).where(table.c.job_opening_id == alias).limit(POOL_LIMIT)).mappings().all()
    row = next((r for r in pool if r["id"] == candidate_id), None)
    if row is None:
        raise HTTPException(404, "Applicant not found for this job")
    view = latest_results(db, user.customer_id, [row], job).get(row["id"])
    result = (view or {}).get("result")
    match = evaluate(job, row, result, vocabulary_for(pool))
    answers = row["questions"] if isinstance(row["questions"], list) else []
    return {**summary(row, match), **{k: v for k, v in match.items() if k != "facts"},
            "facts": {k: v for k, v in match["facts"].items() if k != "skills_text"},
            "skills_text": match["facts"]["skills_text"], "answers": answers,
            "employment_history": (result or {}).get("employment_history"),
            "ai_summary": (result or {}).get("candidate_summary") or [],
            "assessment_status": (view or {}).get("status"), "job": job_header(alias, job)}
