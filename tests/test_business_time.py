from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.core.business_time import company_today
from app.data.imported import SCHEMA, table
from app.modules.workforce.imported_assets import insert


def test_company_today_uses_the_company_timezone(api):
    _, app, _, _ = api
    with app.state.sessions.begin() as db:
        assert company_today(db) == datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata")).date()
        table(db, "OrganizationCompanyProfile").create(db.bind)
        required = {field["key"]: "Synthetic" for field in SCHEMA["OrganizationCompanyProfile"]["fields"]
                    if not field["nullable"] and field["type"] == "String"}
        insert(db, "OrganizationCompanyProfile", {**required, "id": "default", "timezone": "America/Los_Angeles"})
        assert company_today(db) == datetime.now(timezone.utc).astimezone(ZoneInfo("America/Los_Angeles")).date()
