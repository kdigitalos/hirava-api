from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from app.modules.candidate_privacy.service import eligible
from app.modules.recruiting.public_intake import pipeline_table
from test_candidate_offers import setup

BASE = "/api/v1/rms/data-retention"


def age(app, candidate_id, days):
    with app.state.sessions.begin() as db:
        table = pipeline_table(db)
        db.execute(update(table).where(table.c.id == candidate_id).values(updated_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)))


def test_retention_preview_run_and_register(api):
    client, app, users, headers = api
    candidate = setup(api)
    assert client.put(f"/api/candidate?id={candidate}", json={"status": "Rejected"}, headers=headers["recruiter"]).status_code == 200
    overview = client.get(BASE, headers=headers["recruiter"]).json()
    assert overview["settings"] == {**overview["settings"], "retention_days": 180, "automatic": False} and overview["eligible"] == []
    age(app, candidate, 200)
    assert [row["id"] for row in client.get(BASE, headers=headers["hr"]).json()["eligible"]] == [candidate]
    assert client.post(BASE + "/run", headers=headers["hr"]).status_code == 403
    assert client.put(BASE + "/settings", json={"retention_days": 10, "statuses": ["Rejected"], "automatic": True}, headers=headers["admin"]).status_code == 422
    saved = client.put(BASE + "/settings", json={"retention_days": 365, "statuses": ["Rejected"], "automatic": False}, headers=headers["admin"]).json()
    assert saved["retention_days"] == 365 and client.get(BASE, headers=headers["hr"]).json()["eligible"] == []
    assert client.put(BASE + "/settings", json={"retention_days": 90, "statuses": ["Rejected", "Withdrawn"], "automatic": False,
                                                "expected_version": saved["version"]}, headers=headers["admin"]).status_code == 200
    assert client.post(BASE + "/run", headers=headers["admin"]).json() == {"erased": 1}
    record = client.get(f"/api/candidate?id={candidate}", headers=headers["recruiter"]).json()["data"]
    text = str(record)
    assert "synthetic.hire@example.com" not in text and "+919000000001" not in text and "Removed" in text
    assert record["status"] == "Rejected"
    register = client.get(BASE, headers=headers["recruiter"]).json()["register"]
    assert [(row["candidate_id"], row["kind"]) for row in register] == [(candidate, "retention")]
    assert client.post(BASE + "/run", headers=headers["admin"]).json() == {"erased": 0}


def test_erasure_on_request_and_protected_candidates(api):
    client, app, users, headers = api
    candidate = setup(api)
    url = f"{BASE}/candidates/{candidate}/erase"
    assert client.post(url, json={"reason": "No"}, headers=headers["hr"]).status_code == 422
    assert client.post(url, json={"reason": "Candidate asked by email"}, headers=headers["recruiter"]).status_code == 403
    assert client.post(url, json={"reason": "Candidate asked by email"}, headers=headers["hr"]).json()["resume_deleted"] is True
    assert client.post(url, json={"reason": "Candidate asked by email"}, headers=headers["hr"]).status_code == 409
    assert "synthetic.hire@example.com" not in str(client.get(f"/api/candidate?id={candidate}", headers=headers["recruiter"]).json())
    other = setup(api)
    assert client.put(f"/api/candidate?id={other}", json={"status": "Rejected"}, headers=headers["recruiter"]).status_code == 200
    age(app, other, 400)
    from app.agents.models import TalentPool, TalentPoolMember
    with app.state.sessions.begin() as db:
        pool = TalentPool(customer_id=app.state.settings.customer_id, name="Silver medalists", actor_id=users["recruiter"])
        db.add(pool)
        db.flush()
        db.add(TalentPoolMember(customer_id=app.state.settings.customer_id, pool_id=pool.id, candidate_id=other, actor_id=users["recruiter"],
                                review_at=datetime.now(timezone.utc) + timedelta(days=90)))
    with app.state.sessions() as db:
        assert eligible(db, app.state.settings.customer_id) == []
