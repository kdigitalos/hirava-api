"""Optional derived index for file sources (folders, S3, Google Cloud Storage, Azure Blob).

Without an index every search reads every résumé file. With it, each file is read once (and again only when it
changes); later searches read only the files whose derived attributes can match the job. The index keeps no résumé
text and no contact details: stated experience, the location line and keyed hashes of the résumé's terms, which can
be compared with a job's skills but cannot be turned back into words without the server's key.
"""
import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from app.modules.talent_sources.models import TalentSourceIndexEntry
from app.modules.talent_sources.semantic import terms, tokens

DEFAULT_RETENTION_DAYS = 30


def retention(source):
    try:
        days = int((source.config or {}).get("index_retention_days") or DEFAULT_RETENTION_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_RETENTION_DAYS
    return max(1, min(days, 365))


class SourceIndex:
    def __init__(self, db, source, settings):
        self.db, self.source = db, source
        secret = settings.talent_source_key.get_secret_value() or settings.jwt_secret.get_secret_value()
        # A key per tenant and source, so hashes from one source cannot be compared with another's.
        self.key = hashlib.sha256(f"hirava-talent-index:{secret}:{source.customer_id}:{source.id}".encode()).digest()
        self.purge_expired()
        self.entries = {e.ref: e for e in db.scalars(select(TalentSourceIndexEntry).where(
            TalentSourceIndexEntry.customer_id == source.customer_id, TalentSourceIndexEntry.source_id == source.id))}
        self.seen = set()

    def hash(self, term):
        return hmac.new(self.key, term.encode(), hashlib.sha256).hexdigest()[:16]

    def purge_expired(self):
        self.db.execute(delete(TalentSourceIndexEntry).where(TalentSourceIndexEntry.source_id == self.source.id,
                                                             TalentSourceIndexEntry.expires_at < datetime.now(timezone.utc)))

    def get(self, ref, fingerprint):
        self.seen.add(ref)
        entry = self.entries.get(ref)
        if entry is None or entry.fingerprint != fingerprint:
            return None
        return {"experience_years": entry.experience_years, "location": entry.location, "hashes": set(entry.term_hashes or [])}

    def put(self, ref, fingerprint, text):
        from app.modules.resume_library.router import guess_details
        self.seen.add(ref)
        details = guess_details(text or "")
        hashes = sorted({self.hash(t) for t in terms(text)})
        stamp = datetime.now(timezone.utc)
        entry = self.entries.get(ref)
        if entry is None:
            entry = TalentSourceIndexEntry(customer_id=self.source.customer_id, source_id=self.source.id, ref=ref)
            self.db.add(entry)
            self.entries[ref] = entry
        experience = details.get("experience_years")
        entry.fingerprint, entry.term_hashes = fingerprint, hashes
        entry.experience_years = float(experience) if isinstance(experience, (int, float)) else None
        entry.location = (str(details.get("location") or "")[:200]) or None
        entry.indexed_at, entry.expires_at = stamp, stamp + timedelta(days=retention(self.source))
        self.db.flush()
        return {"experience_years": entry.experience_years, "location": entry.location, "hashes": set(hashes)}

    def skill_present(self, hashes, skill):
        from app.agents.job_matching import aliases
        for variant in {skill, *aliases(skill)}:
            words = tokens(variant)
            if not words:
                continue
            if self.hash(" ".join(words)) in hashes or all(self.hash(w) in hashes for w in words):
                return True
        return False

    def fits(self, attributes, skills, filters):
        years = attributes.get("experience_years")
        if years is not None and filters.get("min_experience") is not None and years < filters["min_experience"]:
            return False
        if years is not None and filters.get("max_experience") is not None and years > filters["max_experience"]:
            return False
        place = (attributes.get("location") or "").lower()
        if place and filters.get("location") and filters["location"].lower() not in place:
            return False
        return not skills or any(self.skill_present(attributes["hashes"], s) for s in skills)

    def drop_missing(self):
        """After a full listing, remove entries for files that are no longer in the source."""
        gone = [ref for ref in self.entries if ref not in self.seen]
        if gone:
            self.db.execute(delete(TalentSourceIndexEntry).where(TalentSourceIndexEntry.source_id == self.source.id,
                                                                 TalentSourceIndexEntry.ref.in_(gone)))
        return len(gone)


def stats(db, source):
    count, last = db.execute(select(func.count(), func.max(TalentSourceIndexEntry.indexed_at)).where(
        TalentSourceIndexEntry.customer_id == source.customer_id, TalentSourceIndexEntry.source_id == source.id)).one()
    return {"entries": int(count or 0), "indexed_at": last}


def clear(db, source):
    return db.execute(delete(TalentSourceIndexEntry).where(TalentSourceIndexEntry.customer_id == source.customer_id,
                                                           TalentSourceIndexEntry.source_id == source.id)).rowcount or 0
