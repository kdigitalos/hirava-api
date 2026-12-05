from datetime import date, timedelta

from app.data.imported import table
from app.modules.workforce.imported_assets import insert
from test_imported_leave_attendance import setup_people
from test_roles import fresh_headers

BASE = "/api/reviews"


def cycle_body(**changes):
    today = date.today()
    return {"name": "H2 2026 review", "period_start": (today - timedelta(days=180)).isoformat(), "period_end": today.isoformat(),
            "feedback_due": (today + timedelta(days=7)).isoformat(), "manager_due": (today + timedelta(days=14)).isoformat(),
            "min_peers": 0, "max_peers": 3, **changes}


def answers(form, rating, comment=""):
    return {"answers": {q["id"]: {"rating": rating, "comment": comment} for q in form["cycle"]["questions"]}}


def task(client, headers, role, relation):
    return next(item for item in client.get(BASE + "/my-tasks", headers=headers[role]).json() if item["relation"] == relation)


def test_360_cycle_with_anonymous_peers_manager_rating_and_release(api):
    client, app, users, headers = api
    people = setup_people(api)
    employee = people["employee"]["id"]
    # A fourth person linked to the recruiter account acts as a second peer.
    with app.state.sessions.begin() as db:
        bridge = insert(db, "User", {"auth0Sub": f"local|{users['recruiter']}", "email": "recruiter@example.com", "role": "EMPLOYEE"})
        peer_two = insert(db, "Employee", {"employeeCode": "PEER-2", "firstName": "Synthetic", "lastName": "Peer", "status": "ACTIVE",
                                           "orgSortOrder": 0, "userId": bridge["id"]})["id"]
    recruiter = fresh_headers(app, users["recruiter"])
    assert client.post(BASE + "/cycles", json=cycle_body(), headers=headers["employee"]).status_code == 403
    assert client.post(BASE + "/cycles", json=cycle_body(max_peers=1, min_peers=2), headers=headers["hr"]).status_code == 422
    cycle = client.post(BASE + "/cycles", json=cycle_body(), headers=headers["hr"]).json()
    assert len(cycle["questions"]) == 6 and cycle["status"] == "draft"
    launched = client.post(f"{BASE}/cycles/{cycle['id']}/launch", json={"employee_ids": [employee]}, headers=headers["hr"]).json()
    assert launched["status"] == "active" and launched["progress"]["participants"] == 1
    assert client.post(f"{BASE}/cycles/{cycle['id']}/launch", json={}, headers=headers["hr"]).status_code == 409
    # Employees see only cycles they are part of, without company-wide progress.
    seen = client.get(BASE + "/cycles", headers=headers["employee"]).json()
    assert [c["id"] for c in seen] == [cycle["id"]] and "progress" not in seen[0] and "created_by" not in seen[0]
    assert client.get(BASE + "/cycles", headers=recruiter).json() == []

    mine = client.get(BASE + "/mine", headers=headers["employee"]).json()[0]
    participant = mine["id"]
    peers = f"{BASE}/participants/{participant}/peers"
    assert client.post(peers, json={"employee_ids": [people["manager"]["id"]]}, headers=headers["employee"]).status_code == 422
    assert client.post(peers, json={"employee_ids": [people["other"]["id"], peer_two, people["hr"]["id"], employee]}, headers=headers["employee"]).status_code == 422
    assert client.post(peers, json={"employee_ids": [people["hr"]["id"], peer_two]}, headers=headers["employee"]).json() == {"peers": 2}
    assert client.get(f"{BASE}/participants/{participant}/results", headers=headers["employee"]).status_code == 409

    own = task(client, headers, "employee", "self")
    assert client.post(f"{BASE}/requests/{own['id']}/submit", json={"answers": {}}, headers=headers["employee"]).status_code == 422
    assert client.put(f"{BASE}/requests/{own['id']}", json=answers(own, 4, "Proud of the release"), headers=headers["employee"]).status_code == 200
    assert client.post(f"{BASE}/requests/{own['id']}/submit", json={"answers": {}}, headers=headers["employee"]).json()["status"] == "submitted"
    assert client.put(f"{BASE}/requests/{own['id']}", json=answers(own, 5), headers=headers["employee"]).status_code == 409
    assert client.put(f"{BASE}/requests/{own['id']}", json=answers(own, 5), headers=headers["hr"]).status_code == 404

    first = task(client, headers, "hr", "peer")
    assert first["subject"]["id"] == employee
    assert client.post(f"{BASE}/requests/{first['id']}/submit", json=answers(first, 3, "Great at code reviews"), headers=headers["hr"]).status_code == 200
    # One peer answer is not shown, so nobody can tell who said what.
    early = client.get(f"{BASE}/participants/{participant}/results", headers=headers["manager"]).json()
    assert early["sections"]["peer"] == {"responses": 1, "hidden": True, "questions": []}
    second = task(client, {"peer": recruiter}, "peer", "peer")
    assert client.post(f"{BASE}/requests/{second['id']}/submit", json=answers(second, 5, "Very helpful"), headers=recruiter).status_code == 200
    shown = client.get(f"{BASE}/participants/{participant}/results", headers=headers["manager"]).json()["sections"]["peer"]
    assert not shown["hidden"] and shown["questions"][0]["average"] == 4 and shown["questions"][0]["comments"] == ["Great at code reviews", "Very helpful"]
    assert "reviewer" not in str(shown)
    assert client.get(f"{BASE}/participants/{participant}/results", headers=recruiter).status_code == 404

    final = f"{BASE}/participants/{participant}/finalize"
    assert client.post(final, json={"final_rating": 4.2, "summary": "Strong half with great teamwork."}, headers=headers["employee"]).status_code == 403
    assert client.post(final, json={"final_rating": 4.2, "summary": "Strong half with great teamwork."}, headers=headers["hr"]).status_code == 403
    assert client.post(final, json={"final_rating": 4.2, "summary": "Strong half with great teamwork."}, headers=headers["manager"]).json()["status"] == "finalized"
    team = client.get(f"{BASE}/cycles/{cycle['id']}/participants", headers=headers["manager"]).json()
    assert [(row["employee"]["id"], row["status"], row["peers"]) for row in team] == [(employee, "finalized", 2)]

    assert client.post(f"{BASE}/cycles/{cycle['id']}/release", headers=headers["hr"]).status_code == 409
    assert client.post(f"{BASE}/cycles/{cycle['id']}/close", headers=headers["hr"]).json()["status"] == "closed"
    assert client.post(f"{BASE}/cycles/{cycle['id']}/release", headers=headers["hr"]).status_code == 200
    released = client.get(BASE + "/mine", headers=headers["employee"]).json()[0]["results"]
    assert float(released["final_rating"]) == 4.2 and released["sections"]["manager"]["hidden"] is True
    assert released["sections"]["self"]["questions"][0]["comments"] == ["Proud of the release"]


def test_future_joiners_are_not_put_into_a_cycle(api):
    client, app, _, headers = api
    setup_people(api)
    with app.state.sessions.begin() as db:
        insert(db, "Employee", {"employeeCode": "LATER-1", "firstName": "Future", "lastName": "Joiner", "status": "PROBATION",
                                "orgSortOrder": 0, "hireDate": date.today() + timedelta(days=60)})
    cycle = client.post(BASE + "/cycles", json=cycle_body(), headers=headers["hr"]).json()
    launched = client.post(f"{BASE}/cycles/{cycle['id']}/launch", json={}, headers=headers["hr"]).json()
    # setup_people creates four current employees; the person joining after the period end is left out.
    assert launched["progress"]["participants"] == 4


def test_closing_a_cycle_reminds_managers_of_unrated_reports(api):
    client, _, _, headers = api
    people = setup_people(api)
    cycle = client.post(BASE + "/cycles", json=cycle_body(), headers=headers["hr"]).json()
    client.post(f"{BASE}/cycles/{cycle['id']}/launch", json={"employee_ids": [people["employee"]["id"]]}, headers=headers["hr"])
    assert client.post(f"{BASE}/cycles/{cycle['id']}/close", headers=headers["hr"]).json()["status"] == "closed"
    inbox = client.get("/api/v1/notification-inbox", headers=headers["manager"]).json()["items"]
    assert any("1 of your team still need a final rating" in item["message"] for item in inbox)
