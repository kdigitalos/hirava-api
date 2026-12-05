"""Local job-description fit: how much of the job's important vocabulary a résumé covers. No external AI.

Terms (words and two-word phrases) are taken from the job title, description and required skills, normalised
through a synonym table, and weighted by how rare they are among the résumés being compared (IDF), so a term every
résumé shares counts less than a distinctive one. The score is the weighted share of the job's terms that the résumé
contains; the matched and missing concepts are returned so the recruiter can see why.
"""
import math
import re
from collections import Counter

from app.agents.job_matching import SKILLS

# Extra variants beyond the skill table, folded to one canonical term before comparison.
SYNONYMS = {
    "js": "javascript", "ts": "typescript", "reactjs": "react", "react.js": "react", "nodejs": "node.js", "node": "node.js",
    "k8s": "kubernetes", "postgres": "postgresql", "psql": "postgresql", "mongo": "mongodb", "golang": "go",
    "ml": "machine learning", "ai": "artificial intelligence", "nlp": "natural language processing",
    "dl": "deep learning", "cv": "computer vision", "ci/cd": "cicd", "ci cd": "cicd", "devops": "devops",
    "springboot": "spring boot", "spring-boot": "spring boot", "micro services": "microservices",
    "micro-services": "microservices", "restful": "rest", "rest api": "rest", "rest apis": "rest", "restful apis": "rest",
    "amazon web services": "aws", "google cloud": "gcp", "google cloud platform": "gcp", "microsoft azure": "azure",
    "dotnet": ".net", "c sharp": "c#", "cpp": "c++", "py": "python", "sklearn": "scikit-learn", "tf": "tensorflow",
    "powerbi": "power bi", "ms excel": "excel", "hr": "human resources", "qa": "quality assurance",
    "ui/ux": "ux", "ui ux": "ux", "frontend": "front end", "front-end": "front end", "backend": "back end",
    "back-end": "back end", "fullstack": "full stack", "full-stack": "full stack",
}
for _name, _variants in SKILLS.items():
    for _variant in _variants:
        SYNONYMS.setdefault(_variant, _name.casefold())

STOP = set("""a an and are as at be been being but by can could did do does for from had has have having he her his i if in
into is it its may me more most must my no not of on or our out over per she should so some such than that the their them
then there these they this those to too under up us very was we were what when where which while who will with within
would you your able across also among any etc using use used work working job role candidate candidates team teams
experience experienced years year strong good excellent knowledge skills skill ability responsibilities requirements
required preferred plus including include includes etc minimum min looking join company like well new help
develop developing development ensure various other must-have nice""".split())
TOKEN = re.compile(r"[a-z.][a-z0-9+#.]*[a-z0-9+#]|[a-z]")
MAX_TERMS = 60


MULTI = sorted((v for v in SYNONYMS if re.search(r"[ /-]", v)), key=len, reverse=True)


def normalize(text):
    lowered = (text or "").casefold()
    for variant in MULTI:
        lowered = re.sub(r"(?<![a-z0-9])" + re.escape(variant) + r"(?![a-z0-9])", SYNONYMS[variant], lowered)
    return lowered


def tokens(text):
    """Canonical single words; a multi-word concept ('spring boot') comes back as its words and is rebuilt as a phrase."""
    out = []
    for word in TOKEN.findall(normalize(text)):
        for part in SYNONYMS.get(word.rstrip("."), word.rstrip(".")).split():
            if part not in STOP and len(part) > 1:
                out.append(part)
    return out


# Clause breaks: punctuation (a full stop only when followed by space or the end, so node.js and .net survive), new
# lines and bullets.
CLAUSE = re.compile(r"[,;:!?()\[\]|\n•·]+|\.(?=\s|$)|\s-\s")


def terms(text):
    """Canonical words plus two-word phrases inside one clause ('spring boot', 'machine learning'), never across a
    comma or sentence break."""
    out = set()
    for clause in CLAUSE.split(normalize(text)):
        words = tokens(clause)
        out.update(words)
        out.update(f"{a} {b}" for a, b in zip(words, words[1:]))
    return out


def job_text(job, skills):
    details = job.job_details or {}
    parts = [job.title or "", job.title or "", job.description or "", ", ".join(skills), ", ".join(skills),
             str(details.get("role") or ""), str(details.get("department") or "")]
    return "\n".join(parts)


class Comparator:
    """Built once per search: the job's weighted terms, with IDF taken over the résumés retrieved for it."""

    def __init__(self, job, skills, documents):
        # Skills in canonical form ("REST APIs" -> "rest", "Spring-Boot" -> "spring boot").
        self.skills = [" ".join(tokens(s)) for s in skills if tokens(s)]
        # Multi-word concepts worth naming on their own: required skills and known technology phrases.
        self.phrases = {s for s in self.skills if " " in s} | {v for v in SYNONYMS.values() if " " in v}
        text = job_text(job, skills)
        job_terms = Counter(t for clause in CLAUSE.split(normalize(text)) for t in tokens(clause))
        job_terms.update(t for t in terms(text) if " " in t)
        docs = [terms(d) for d in documents]
        n = max(1, len(docs))
        frequency = Counter(t for d in docs for t in d)
        weighted = {}
        for term, count in job_terms.items():
            if count <= 0:
                continue
            idf = math.log((n + 1) / (frequency.get(term, 0) + 1)) + 1
            # Required skills are what the job is about, so they carry extra weight.
            boost = 2.0 if term in self.skills or SYNONYMS.get(term) in self.skills else 1.0
            # A phrase only adds detail to words already counted, so it carries half weight.
            weighted[term] = (1 + math.log(count)) * idf * boost * (0.5 if " " in term else 1.0)
        # Only the strongest terms: a long description should not dilute the score with incidental words.
        self.weights = dict(sorted(weighted.items(), key=lambda kv: -kv[1])[:MAX_TERMS])
        self.total = sum(self.weights.values()) or 1

    def fit(self, text):
        present = terms(text)
        matched = [t for t in self.weights if t in present]
        missing = [t for t in self.weights if t not in present]
        covered = sum(self.weights[t] for t in matched) / self.total
        # Full coverage is unrealistic for prose; 70% of the job's weighted vocabulary is treated as a complete fit.
        score = round(min(1.0, covered / 0.7) * 100) if self.weights else None
        return {"score": score, "matched": self.explain(matched)[:12], "missing": self.explain(missing)[:8]}

    def explain(self, found):
        """Whole concepts for people: a known phrase ('spring boot') replaces its words, other word pairs are left out,
        and required skills come first."""
        phrases = [t for t in found if " " in t and t in self.phrases]
        covered = {w for p in phrases for w in p.split()}
        words = [t for t in found if " " not in t and t not in covered]
        return sorted(phrases + words, key=lambda t: (t not in self.skills, -self.weights[t]))
