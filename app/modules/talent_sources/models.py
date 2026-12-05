"""Zero-copy talent sources: client-owned candidate repositories Hirava searches in place.

Only the connection settings (secrets encrypted) and an access log are stored here. Candidate records and résumés
stay in the client's source; search results are computed on demand and not saved.
"""
from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class TalentSource(Record):
    __tablename__ = "talent_sources"
    name: Mapped[str] = mapped_column(String(120))
    # postgres | s3 | folder
    kind: Mapped[str] = mapped_column(String(20))
    # Non-secret settings: host, database, table and field mapping, bucket and prefix, folder path, limits.
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    # Fernet token of the secret settings (password, access keys); never returned by the API.
    secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="untested")  # untested | ok | failed
    status_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TalentSourceEvent(Record):
    """Who accessed which source, why, and which candidate records were read."""
    __tablename__ = "talent_source_events"
    source_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    source_name: Mapped[str] = mapped_column(String(120), default="")
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(200), default="")
    # created | updated | deleted | tested | searched | viewed | downloaded | added_to_job
    action: Mapped[str] = mapped_column(String(30))
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    purpose: Mapped[str] = mapped_column(String(300), default="")
    record_refs: Mapped[list] = mapped_column(JSON, default=list)
    result_count: Mapped[int] = mapped_column(Integer, default=0)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class TalentSourceIndexEntry(Record):
    """Optional derived index of a file source, so a search reads only résumés that can match.

    It holds no résumé text and no contact details: only the stated experience, the location line and keyed hashes
    of the terms in the résumé (which can be matched against a job's skills but not read back). Entries expire after
    the source's retention period and are deleted with the source or on request."""
    __tablename__ = "talent_source_index"
    source_id: Mapped[str] = mapped_column(String(36), index=True)
    ref: Mapped[str] = mapped_column(String(1000))
    fingerprint: Mapped[str] = mapped_column(String(200))
    experience_years: Mapped[float | None] = mapped_column(Float, nullable=True)
    location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    term_hashes: Mapped[list] = mapped_column(JSON, default=list)
    indexed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
