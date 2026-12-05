"""Stage B/C: understand each retrieved record and score it against the job, with evidence. Nothing is stored."""
import re
from datetime import datetime, timezone

from app.agents.applicant_match import evaluate, job_skills
from app.agents.job_matching import aliases
from app.modules.recruiting.public_intake import field


def guess(text):
    from app.modules.resume_library.router import guess_details
    return guess_details(text or "")


def as_row(record, details):
    """Shape a source record like an application so the standard match engine can score it."""
    name = record.get("name") or details.get("name") or ""
    first, _, last = name.partition(" ")
    skills = record.get("skills") or ""
    if isinstance(skills, (list, tuple)):
        skills = ", ".join(map(str, skills))
    detected = ", ".join(details.get("skills") or [])
    values = [("firstName", first), ("lastName", last), ("email", record.get("email") or details.get("email") or ""),
              ("mobile", record.get("phone") or details.get("phone") or ""),
              ("totalExperience", record.get("experience") if record.get("experience") not in (None, "") else details.get("experience_years")),
              ("currentLocation", record.get("location") or details.get("location") or ""), ("noticePeriod", record.get("notice") or ""),
              ("currentCTC", record.get("current_ctc") or ""), ("expectedCTC", record.get("expected_ctc") or ""),
              ("currentJobTitle", record.get("title") or ""),
              # The skills the record lists plus the résumé text, so a skill evidenced only in the résumé still counts.
              ("skills", "\n".join(x for x in (str(skills), detected, record.get("text") or "") if x))]
    return {"object": [field(k, k, "" if v is None else str(v)) for k, v in values]}


SKILL_LIST_LINE = re.compile(r"^\s*(key\s+)?(technical\s+)?skills?\b|^\s*technologies\b|^\s*tech\s+stack\b", re.I)


def evidence(text, skills, width=160):
    """Quotes from the résumé that show each required skill. A line describing work (a role, a project) is preferred over
    a bare skills list; skills found on the same line share one quote."""
    lines = [re.sub(r"\s+", " ", line).strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    quotes: dict[str, list[str]] = {}
    for skill in skills:
        # Any known variant counts ("Spring-Boot" for Spring Boot, "Amazon Web Services" for AWS).
        variants = sorted({skill, *aliases(skill)}, key=len, reverse=True)
        pattern = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(v).replace(r"\ ", r"[\s-]?") for v in variants) + r")(?![A-Za-z0-9])", re.I)
        hits = [line for line in lines if pattern.search(line)]
        if not hits:
            continue
        best = next((line for line in hits if not SKILL_LIST_LINE.search(line)), hits[0])
        quote = best if len(best) <= width else best[:width].rsplit(" ", 1)[0] + "…"
        quotes.setdefault(quote, []).append(skill)
    return [{"skill": ", ".join(found), "skills": found, "quote": quote} for quote, found in quotes.items()][:8]


def profile_text(record):
    """Everything a record says about the person's work: title, listed skills and résumé text."""
    skills = record.get("skills") or ""
    if isinstance(skills, (list, tuple)):
        skills = ", ".join(map(str, skills))
    return "\n".join(str(x) for x in (record.get("title") or "", skills, record.get("text") or "") if x)


def score(job, record, source, gate=True, comparator=None, weights=None):
    details = guess(record.get("text"))
    skills = job_skills(job)
    # The job-description fit is computed locally (no AI) from the résumé text and the record's own fields.
    text = profile_text(record)
    fit = comparator.fit(text) if comparator and text.strip() else None
    result = evaluate(job, as_row(record, details), weights=weights, extra={"requirements": fit["score"]} if fit else None)
    missing = [c["skill"] for c in result["skills"] if c["status"] == "missing"]
    facts = result["facts"]
    return {
        "source_id": source.id, "source_name": source.name, "ref": record["ref"], "file_name": record.get("file_name"),
        "name": facts["name"] if facts["name"] != "Unnamed candidate" else (record.get("file_name") or record["ref"]),
        "email": facts["email"] or None, "phone": facts["phone"] or None, "location": facts["location"] or None,
        "experience_years": facts["experience_years"], "title": facts["title"] or None,
        "score": result["score"], "label": result["label"],
        # Here "requirements" is the local job-description fit, not an AI assessment, so it is named for what it is.
        "breakdown": [{**b, "label": "Job description fit"} if b["key"] == "requirements" and fit else b for b in result["breakdown"]],
        "skills": result["skills"], "highlights": result["highlights"], "gaps": result["gaps"],
        "missing_mandatory": missing, "passes_mandatory": not missing,
        "evidence": evidence(record.get("text") or "", skills),
        "concepts": {"matched": fit["matched"], "missing": fit["missing"]} if fit else None,
        "source_updated_at": record.get("updated_at"), "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def rank(results, gate=True):
    """Highest score first; with the mandatory gate on, anyone missing a required skill goes below everyone who has them all."""
    return sorted(results, key=lambda r: ((not r["passes_mandatory"]) if gate else False, -(r["score"] if r["score"] is not None else -1)))
