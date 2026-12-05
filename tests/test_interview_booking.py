from datetime import datetime, timedelta, timezone

from app.agents.models import InterviewReservation
from test_candidate_offers import setup

BASE = "/api/v1/rms/interview-invites"
PUBLIC = "/api/v1/careers/interview-booking"


def slot(days, hour):
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)


def test_candidate_books_a_free_slot_and_it_becomes_the_interview(api):
    client, app, users, headers = api
    candidate = setup(api)
    from app.modules.recruiting.pipeline_interviews import interview_table
    with app.state.sessions.begin() as db:
        interview_table(db).create(db.bind, checkfirst=True)
        interview_table(db, True).create(db.bind, checkfirst=True)
    first, second = slot(2, 5), slot(3, 6)
    body = {"candidate_id": candidate, "interviewer_ids": [users["interviewer"]], "slots": [first.isoformat(), second.isoformat()],
            "duration_minutes": 45, "meeting_platform": "Google Meet", "interview_type": "Video"}
    assert client.post(BASE, json={**body, "slots": [(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()]}, headers=headers["recruiter"]).status_code == 422
    assert client.post(BASE, json={**body, "interviewer_ids": ["missing"]}, headers=headers["recruiter"]).status_code == 422
    assert client.post(BASE, json=body, headers=headers["employee"]).status_code == 403
    created = client.post(BASE, json=body, headers=headers["recruiter"])
    assert created.status_code == 201, created.text
    invite = created.json()
    assert invite["round"] == 1 and invite["booking_path"].startswith("/book-interview#") and "link_hash" not in invite
    assert client.post(BASE, json=body, headers=headers["recruiter"]).status_code == 409
    token = invite["booking_path"].split("#", 1)[1]

    view = client.get(f"{PUBLIC}/{token}").json()
    assert view["candidate_name"] == "Synthetic Hire" and len(view["available_slots"]) == 2 and view["status"] == "open"
    assert client.get(f"{PUBLIC}/not-a-real-token-value-123456").status_code == 404
    # The interviewer gets busy at the first time: it disappears and cannot be booked.
    with app.state.sessions.begin() as db:
        db.add(InterviewReservation(customer_id=app.state.settings.customer_id, interview_id=999, slot_ref="other", reviewer_id=users["interviewer"],
                                    starts_at=first - timedelta(minutes=15), ends_at=first + timedelta(minutes=30)))
    assert client.get(f"{PUBLIC}/{token}").json()["available_slots"] == [second.isoformat()]
    assert client.post(f"{PUBLIC}/{token}", json={"starts_at": first.isoformat()}).status_code == 409
    assert client.post(f"{PUBLIC}/{token}", json={"starts_at": slot(4, 7).isoformat()}).status_code == 422
    booked = client.post(f"{PUBLIC}/{token}", json={"starts_at": second.isoformat()})
    assert booked.status_code == 200, booked.text
    assert booked.json()["round"] == 1
    assert client.post(f"{PUBLIC}/{token}", json={"starts_at": second.isoformat()}).status_code == 409
    interview = client.get(f"/api/interview?candidateId={candidate}", headers=headers["recruiter"]).json()["data"]
    assert len(interview) == 1 and interview[0]["duration"] == "45"
    assert [row["status"] for row in client.get(f"{BASE}?candidate_id={candidate}", headers=headers["hr"]).json()] == ["booked"]

    # The next link offers round 2, and booking it fills the next stage of the same interview.
    third = slot(5, 8)
    again = client.post(BASE, json={**body, "slots": [third.isoformat()]}, headers=headers["recruiter"]).json()
    assert again["round"] == 2
    second_token = again["booking_path"].split("#", 1)[1]
    assert client.post(f"{PUBLIC}/{second_token}", json={"starts_at": third.isoformat()}).json()["round"] == 2
    parent = client.get(f"/api/interview?candidateId={candidate}", headers=headers["recruiter"]).json()["data"][0]
    assert parent["S2"]
    cancelled = client.post(BASE, json={**body, "slots": [slot(6, 9).isoformat()]}, headers=headers["recruiter"]).json()
    assert client.post(f"{BASE}/{cancelled['id']}/cancel", headers=headers["recruiter"]).json()["status"] == "cancelled"
    assert client.get(f"{PUBLIC}/{cancelled['booking_path'].split('#', 1)[1]}").json()["available_slots"] == []
