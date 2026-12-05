"""Calendar dates in the company's own timezone, so 'today' matches what people see on their wall clock."""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ZONE = "Asia/Kolkata"


def company_zone(db):
    from sqlalchemy import select
    from app.data.imported import has_table, table
    name = None
    try:
        profile = table(db, "OrganizationCompanyProfile")
        if has_table(db, profile):
            name = db.scalar(select(profile.c.timezone).where(profile.c.timezone.is_not(None)).limit(1))
    except Exception:  # A missing or partial company profile falls back to the default zone.
        name = None
    try:
        return ZoneInfo((name or "").strip() or DEFAULT_ZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_ZONE)


def company_today(db) -> date:
    return datetime.now(timezone.utc).astimezone(company_zone(db)).date()


def default_today() -> date:
    """Today in the default company zone, for validators that have no database session."""
    return datetime.now(timezone.utc).astimezone(ZoneInfo(DEFAULT_ZONE)).date()
