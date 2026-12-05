"""Tenant-scoped talent rediscovery using saved skill evidence; no provider I/O."""
import re
from collections import Counter, defaultdict
from sqlalchemy import select

from app.data.database import utcnow
from app.data.imported import has_table
from app.modules.recruiting.models import JobReference, Requisition
from app.modules.recruiting.public_intake import pipeline_table


SKILLS = {
    "Python": ["python"], "Django": ["django"], "Flask": ["flask"], "FastAPI": ["fastapi"],
    "SQL": ["sql"], "PostgreSQL": ["postgresql", "postgres"], "MySQL": ["mysql"],
    "JavaScript": ["javascript"], "TypeScript": ["typescript"], "React": ["react", "reactjs", "react.js"],
    "Node.js": ["node.js", "nodejs"], "Java": ["java"], "C++": ["c++"], "C#": ["c#"],
    ".NET": [".net", "dotnet"], "Git": ["git"], "Docker": ["docker"], "Kubernetes": ["kubernetes", "k8s"],
    "AWS": ["aws", "amazon web services"], "Azure": ["azure"], "GCP": ["gcp", "google cloud"],
    "REST APIs": ["rest api", "rest apis", "restful api", "restful apis"],
    "HTML": ["html"], "CSS": ["css"], "Linux": ["linux"], "MongoDB": ["mongodb"],
    "Redis": ["redis"], "Excel": ["excel"], "Power BI": ["power bi"], "Tableau": ["tableau"],
    "Salesforce": ["salesforce"], "Figma": ["figma"], "Communication": ["communication"],
    "Project management": ["project management"], "Accounting": ["accounting"],
}


# Phrases candidates type into a skills box that are not skills a job description would name.
NOT_SKILLS = {"and", "etc", "others", "other", "na", "n/a", "nil", "none", "good", "basic", "basics", "skills",
              "fresher", "team player", "hard working", "hardworking", "quick learner", "self motivated"}
LEARN_MIN_PROFILES = 2
DESCRIPTION_SKILL_LIMIT = 15


def find(text, term):
    return re.search(r"(?<![\w+#])" + re.escape(term) + r"(?![\w+#])", text, re.I)


def contains(text, term):
    return bool(find(text, term))


def known(term):
    folded = term.casefold()
    return any(folded in [name.casefold(), *variants] for name, variants in SKILLS.items())


def learned_skills(skill_texts):
    """Skills this company's candidates actually list, kept when at least two profiles name them."""
    profiles, spellings = Counter(), defaultdict(Counter)
    for text in skill_texts:
        if not isinstance(text, str):
            continue
        seen = set()
        for part in re.split(r"[,;|\n•]+", text):
            skill = re.sub(r"\s+", " ", part).strip(" .-*:()")
            key = skill.casefold()
            if (not 2 <= len(skill) <= 40 or len(skill.split()) > 4 or not re.search(r"[^\W\d_]", skill)
                    or key in NOT_SKILLS or re.search(r"\d\s*\+?\s*(years?|yrs?|months?)\b", key) or known(key)):
                continue
            if key not in seen:
                seen.add(key)
                profiles[key] += 1
            spellings[key][skill] += 1
    return [spellings[key].most_common(1)[0][0] for key, count in profiles.items() if count >= LEARN_MIN_PROFILES]


def description_skills(description, vocabulary=()):
    """Known and learned skills named in a job description, in the order they appear."""
    found = {}
    for name, variants in [*SKILLS.items(), *((skill, [skill]) for skill in vocabulary)]:
        positions = [match.start() for term in variants if (match := find(description or "", term))]
        if positions and name.casefold() not in {skill.casefold() for skill in found}:
            found[name] = min(positions)
    return sorted(found, key=found.get)[:DESCRIPTION_SKILL_LIMIT]


def tenant_skill_texts(db, customer_id, limit=5000):
    table = pipeline_table(db)
    if not has_table(db, table):
        return []
    query = (select(table.c.object).join(JobReference, JobReference.id == table.c.job_opening_id)
             .join(Requisition, Requisition.id == JobReference.requisition_id)
             .where(Requisition.customer_id == customer_id).order_by(table.c.updated_at.desc()).limit(limit))
    return [fields({"object": value}).get("skills") for value in db.scalars(query)]


def aliases(term):
    for name, variants in SKILLS.items():
        if term.casefold() in [name.casefold(), *variants]:
            return variants
    return [term]


def fields(row):
    return {item.get("name"): item.get("value") for item in (row["object"] or [])
            if isinstance(item, dict)} if isinstance(row["object"], list) else {}


def recommendations(db, job):
    explicit = (job.job_details or {}).get("required_skills", [])
    required = list(dict.fromkeys(value.strip() for value in explicit if isinstance(value, str) and value.strip())) if isinstance(explicit, list) else []
    method = "required_skills" if required else "description_skill_mentions"
    result = {"generated_at": utcnow().isoformat(), "method": method, "required_skills": required,
              "candidates": [], "scanned_profiles": 0, "profiles_without_skills": 0,
              "pool_truncated": False, "matching_candidates": 0,
              "notice": "Skill overlap is a discovery aid, not a hiring suitability score. Verify current skills, availability and interest."}
    table = pipeline_table(db)
    pool = []
    if has_table(db, table):
        query = (select(table).join(JobReference, JobReference.id == table.c.job_opening_id)
                 .join(Requisition, Requisition.id == JobReference.requisition_id)
                 .where(Requisition.customer_id == job.customer_id, Requisition.id != job.id)
                 .order_by(table.c.updated_at.desc(), table.c.id.desc()).limit(5001))
        pool = db.execute(query).mappings().all()
    if not required:
        # No explicit list: read the description using built-in skills plus skills this company's candidates list.
        required = description_skills(job.description, learned_skills(fields(row).get("skills") for row in pool[:5000]))
    unique = {}
    for skill in required:
        key = tuple(aliases(skill.lower()))
        unique.setdefault(key, skill)
    required = result["required_skills"] = list(unique.values())
    if not required:
        result["notice"] = "Add Required skills to this job to get candidate recommendations."
        return result
    if not has_table(db, table):
        result["notice"] = "No saved recruitment profiles are available yet."
        return result
    target_alias = db.scalar(select(JobReference.id).where(JobReference.requisition_id == job.id))
    target_emails = set()
    for row in db.execute(select(table).where(table.c.job_opening_id == target_alias)).mappings():
        email = fields(row).get("email")
        if isinstance(email, str) and email.strip():
            target_emails.add(email.strip().casefold())
    result["pool_truncated"] = len(pool) > 5000
    by_person = {}
    for row in pool[:5000]:
        data = fields(row)
        email = data.get("email", "")
        email = email.strip().casefold() if isinstance(email, str) else ""
        if email and email in target_emails:
            continue
        result["scanned_profiles"] += 1
        skill_text = data.get("skills", "")
        if not isinstance(skill_text, str) or not skill_text.strip():
            result["profiles_without_skills"] += 1
            continue
        matched = [skill for skill in required if any(contains(skill_text, term) for term in aliases(skill))]
        if not matched:
            continue
        name = " ".join(str(data.get(key) or "").strip() for key in ("firstName", "lastName")).strip()
        candidate = {"candidate_id": row["id"], "source_job_id": row["job_opening_id"],
            "name": name or "Unnamed candidate", "matched_skills": matched,
            "missing_skills": [skill for skill in required if skill not in matched],
            "skill_evidence": skill_text, "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
            "source_status": row["status"] or "Unassessed"}
        key = email or f"candidate:{row['id']}"
        if key not in by_person or len(matched) > len(by_person[key]["matched_skills"]):
            by_person[key] = candidate
    ranked = sorted(by_person.values(), key=lambda item: (-len(item["matched_skills"]),
                                                         -(item["candidate_id"])))
    result["matching_candidates"] = len(ranked)
    result["candidates"] = ranked[:20]
    return result
