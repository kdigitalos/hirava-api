"""Explainable applicant-to-job match: AI skill evidence plus plain calculations; advisory only."""
import re
from datetime import date

from app.agents.job_matching import aliases, contains, description_skills, learned_skills

# Default share of each part in the overall match. Parts without data are left out and the rest re-weighted.
WEIGHTS = {"skills": 40, "requirements": 20, "experience": 15, "location": 10, "notice": 10, "compensation": 5}
LABELS = {"skills": "Skills match", "requirements": "Job requirements", "experience": "Experience match",
          "location": "Location match", "notice": "Notice period", "compensation": "Compensation"}
ADVISORY = "Advisory only. A recruiter reviews the evidence and makes every hiring decision."


def number(value):
    match = re.search(r"\d+(?:\.\d+)?", str(value or "").replace(",", ""))
    return float(match[0]) if match else None


def years(value):
    """'6.8', '6 years 8 months', '5+ yrs' -> years."""
    text = str(value or "").lower()
    found = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?|y\b)", text)
    months = re.search(r"(\d+)\s*(?:months?|mos?)\b", text)
    if found or months:
        return round((float(found[1]) if found else 0) + (int(months[1]) / 12 if months else 0), 1)
    return number(text)


def days(value):
    """'30', '30 days', '2 months', 'Immediate' -> days."""
    text = str(value or "").lower()
    if not text.strip():
        return None
    if "immediate" in text:
        return 0
    amount = number(text)
    if amount is None:
        return None
    return round(amount * (30 if "month" in text else 7 if "week" in text else 1))


def amount(value):
    """Yearly pay: '1800000', '18 LPA', '18L', '1.2 Cr' -> rupees (or the job's currency units)."""
    text = str(value or "").lower().replace(",", "")
    base = number(text)
    if base is None:
        return None
    if re.search(r"\bcr|crore", text):
        return base * 10_000_000
    if re.search(r"lpa|lakh|lac|\d\s*l\b", text):
        return base * 100_000
    return base


def money(value):
    if value is None:
        return ""
    return f"₹{value / 100_000:.1f} LPA" if value >= 100_000 else f"₹{value:,.0f}"


def experience_from_history(history):
    """Total months covered by resume work history, counting overlapping jobs once."""
    spans = []
    for entry in (history or {}).get("entries") or []:
        try:
            start = date.fromisoformat(str(entry.get("start_date"))[:7] + "-01")
            end = date.today() if entry.get("ongoing") else date.fromisoformat(str(entry.get("end_date"))[:7] + "-01")
        except ValueError:
            continue
        if end >= start:
            spans.append((start.year * 12 + start.month, end.year * 12 + end.month))
    total, last = 0, None
    for start, end in sorted(spans):
        if last is None or start > last:
            total, last = total + end - start, end
        elif end > last:
            total, last = total + end - last, end
    return round(total / 12, 1) if spans else None


def fields(row):
    return {f.get("name"): f.get("value") for f in (row.get("object") or []) if isinstance(f, dict)} if isinstance(row.get("object"), list) else {}


def candidate_facts(row, result=None):
    data = fields(row)
    history = (result or {}).get("employment_history")
    stated = years(data.get("totalExperience") or data.get("experienceC") or data.get("experience"))
    return {
        "name": " ".join(str(data.get(k) or "").strip() for k in ("firstName", "lastName")).strip() or "Unnamed candidate",
        "email": data.get("email") or "", "phone": data.get("mobile") or data.get("phone") or "",
        "title": data.get("currentJobTitle") or "", "company": data.get("currentCompany") or "",
        "skills_text": data.get("skills") if isinstance(data.get("skills"), str) else "",
        "experience_years": stated if stated is not None else experience_from_history(history),
        "experience_source": "stated" if stated is not None else "resume" if history else None,
        "location": str(data.get("currentLocation") or data.get("location") or "").strip(),
        "notice_days": days(data.get("noticePeriod")),
        "current_ctc": amount(data.get("currentCTC")), "expected_ctc": amount(data.get("expectedCTC")),
        "resume": data.get("resume") if isinstance(data.get("resume"), str) else None,
        "education": data.get("education") or "", "work_experience": data.get("workExperience") or "",
    }


def job_skills(job, vocabulary=()):
    explicit = (job.job_details or {}).get("required_skills")
    skills = [s.strip() for s in explicit if isinstance(s, str) and s.strip()] if isinstance(explicit, list) else []
    return list(dict.fromkeys(skills)) or description_skills(job.description, vocabulary)


def skill_chips(skills, facts, result):
    """matched / partial / missing per required skill, using the profile and the AI's resume evidence."""
    findings = {f.get("criterion_id"): f for f in (result or {}).get("findings") or []}
    criteria = (result or {}).get("criteria") or []
    chips = []
    for skill in skills:
        terms = aliases(skill)
        status = "matched" if any(contains(facts["skills_text"], t) for t in terms) else "missing"
        for criterion in criteria:
            if any(contains(criterion.get("description", ""), t) for t in terms):
                verdict = findings.get(criterion.get("id"), {}).get("status")
                if verdict == "evidenced":
                    status = "matched"
                elif verdict == "partially_evidenced" and status == "missing":
                    status = "partial"
        chips.append({"skill": skill, "status": status})
    return chips


def parts(job, facts, chips, result):
    details = job.job_details or {}
    found = {}
    if chips:
        found["skills"] = round(100 * sum(1 if c["status"] == "matched" else 0.5 if c["status"] == "partial" else 0 for c in chips) / len(chips))
    if result and result.get("jd_evidence_score") is not None:
        found["requirements"] = round(float(result["jd_evidence_score"]))
    need = details.get("experience_years")
    if isinstance(need, (int, float)) and need > 0 and facts["experience_years"] is not None:
        found["experience"] = round(min(1, facts["experience_years"] / need) * 100)
    place = str(details.get("location") or "").strip()
    if str(details.get("work_mode") or "").lower() == "remote":
        found["location"] = 100
    elif place and facts["location"]:
        same = any(part.strip() and contains(facts["location"], part.strip()) for part in re.split(r"[,/|]", place))
        found["location"] = 100 if same else 0
    allowed = days(details.get("notice_period"))
    if allowed is not None and facts["notice_days"] is not None:
        found["notice"] = 100 if facts["notice_days"] <= allowed else round(max(0, 100 - (facts["notice_days"] - allowed) / max(allowed, 15) * 100))
    ceiling = details.get("salary_max") or details.get("budget")
    ceiling = float(ceiling) if ceiling not in (None, "") else None
    if ceiling and facts["expected_ctc"] is not None:
        over = (facts["expected_ctc"] - ceiling) / ceiling
        found["compensation"] = 100 if over <= 0 else round(max(0, 100 - over * 400))
    return found


def label(score):
    if score is None:
        return "Not enough data"
    return "Strong match" if score >= 80 else "Good match" if score >= 65 else "Partial match" if score >= 50 else "Low match"


def evaluate(job, row, result=None, vocabulary=(), weights=None, extra=None):
    """Match for one applicant. `result` is the latest fresh AI screening result, or None.
    `weights` overrides the share of each part; `extra` supplies part scores computed elsewhere (e.g. a local
    job-description fit for "requirements" when there is no AI result)."""
    shares = {k: max(0, int((weights or {}).get(k, WEIGHTS[k]))) for k in WEIGHTS}
    facts = candidate_facts(row, result)
    # Without listed skills or AI resume evidence there is nothing to compare, which is not the same as a 0% match.
    chips = skill_chips(job_skills(job, vocabulary), facts, result) if facts["skills_text"].strip() or result else []
    found = parts(job, facts, chips, result)
    for key, value in (extra or {}).items():
        if key in WEIGHTS and value is not None and key not in found:
            found[key] = value
    weight = sum(shares[k] for k in found)
    score = round(sum(found[k] * shares[k] for k in found) / weight) if weight else None
    details = job.job_details or {}
    highlights, gaps = [], []
    matched = [c["skill"] for c in chips if c["status"] == "matched"]
    if chips:
        (highlights if len(matched) == len(chips) else gaps if not matched else highlights).append(
            f"{len(matched)}/{len(chips)} required skills matched")
    for chip in chips:
        if chip["status"] == "partial":
            gaps.append(f"{chip['skill']} – limited evidence")
        elif chip["status"] == "missing":
            gaps.append(f"{chip['skill']} – not found in profile or resume")
    if "experience" in found:
        text = f"{facts['experience_years']:g} years experience (job asks {details.get('experience_years')}+)"
        (highlights if found["experience"] == 100 else gaps).append(text)
    if "location" in found:
        (highlights if found["location"] == 100 else gaps).append(
            "Location matches" if found["location"] == 100 else f"Based in {facts['location']}; job is in {details.get('location')}")
    if "notice" in found:
        text = f"Notice period {facts['notice_days']} days"
        (highlights if found["notice"] == 100 else gaps).append(text + ("" if found["notice"] == 100 else f" (job allows {details.get('notice_period')})"))
    if "compensation" in found and found["compensation"] < 100:
        ceiling = float(details.get("salary_max") or details.get("budget"))
        gaps.append(f"Expected CTC {money(facts['expected_ctc'])} – {money(facts['expected_ctc'] - ceiling)} above budget")
    elif "compensation" in found:
        highlights.append("Expected CTC within budget")
    missing = [LABELS[k] for k in WEIGHTS if k not in found]
    if score is None:
        advice = "Not enough information to compare this applicant with the job yet. Run the AI assessment or complete the profile."
    elif score >= 80:
        advice = "Meets most of the job's requirements on the available evidence. Consider shortlisting after reviewing the resume."
    elif score >= 65:
        advice = "A good partial fit. Review the gaps below before deciding."
    elif score >= 50:
        advice = "Meets some requirements. Check the gaps carefully; an interview may clarify them."
    else:
        advice = "Few requirements are evidenced. Review the resume before deciding; missing data can lower this score."
    return {"score": score, "label": label(score), "weights": {k: shares[k] for k in found},
            "breakdown": [{"key": k, "label": LABELS[k], "score": found.get(k)} for k in WEIGHTS],
            "skills": chips, "highlights": highlights, "gaps": gaps, "not_scored": missing,
            "recommendation": {"label": label(score), "text": advice, "notice": ADVISORY},
            "ai_assessed": bool(result), "facts": facts}


def vocabulary_for(rows):
    return learned_skills(fields(row).get("skills") for row in rows)
