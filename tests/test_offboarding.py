from datetime import datetime, timezone

from app.core.models import User
from app.data.imported import find, table
from app.modules.workforce.imported_assets import insert
from test_imported_leave_attendance import setup_people


def setup_exit(api):
    client, app, _, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ("Department", "JobTitle", "ExitRequest", "FnfSettlement", "AssetAssignment", "OrganizationCompanyProfile"):
            table(db, model).create(db.bind)
    response = client.post("/api/exit-requests", json={"resignationDate": "2026-10-01", "lastWorkingDate": "2026-10-31",
                           "reason": "Synthetic resignation", "exitType": "Resignation"}, headers=headers["employee"])
    assert response.status_code == 201, response.text
    return people, response.json()["id"]


def test_manager_acceptance_interview_privacy_and_team_view(api):
    client, _, _, headers = api
    _, exit_id = setup_exit(api)
    url = f"/api/offboarding/exits/{exit_id}"
    assert client.get(url, headers=headers["recruiter"]).status_code == 403
    assert client.get(url, headers=headers["manager"]).json()["viewer"] == {"hr": False, "owner": False, "manager": True, "filed_it": False, "admin": False}
    accept = url + "/manager-acceptance"
    assert client.post(accept, json={"note": "Self acceptance"}, headers=headers["employee"]).status_code == 403
    response = client.post(accept, json={"note": "Discussed handover"}, headers=headers["manager"])
    assert response.status_code == 200, response.text
    assert response.json()["exit"]["status"] == "PENDING_HR" and response.json()["workflow"]["manager_status"] == "accepted"
    assert client.post(accept, json={"note": "Twice"}, headers=headers["manager"]).status_code == 409
    team = client.get("/api/offboarding/team-exits", headers=headers["manager"]).json()
    assert [row["managerStatus"] for row in team] == ["accepted"]
    assert client.get("/api/offboarding/team-exits", headers=headers["employee"]).json() == []
    interview = {"primary_reason": "career_growth", "rating_manager": 4, "rating_culture": 4, "rating_growth": 2,
                 "would_recommend": True, "would_return": True, "feedback": "Synthetic feedback"}
    assert client.put(url + "/interview", json=interview, headers=headers["manager"]).status_code == 403
    assert client.put(url + "/interview", json={**interview, "rating_manager": 9}, headers=headers["employee"]).status_code == 422
    assert client.put(url + "/interview", json=interview, headers=headers["employee"]).status_code == 200
    # The interview is shared with HR and the employee, never with the manager it may describe.
    assert "interview" not in client.get(url, headers=headers["manager"]).json()["workflow"]
    assert client.get(url, headers=headers["hr"]).json()["workflow"]["interview"]["rating_growth"] == 2
    assert client.put(url + "/rehire", json={"eligible": True}, headers=headers["manager"]).status_code == 403
    assert client.put(url + "/rehire", json={"eligible": False, "note": "Synthetic"}, headers=headers["hr"]).status_code == 200
    assert "rehire_eligible" not in client.get(url, headers=headers["employee"]).json()["workflow"]
    assert client.get(url, headers=headers["hr"]).json()["workflow"]["rehire_eligible"] is False


def test_assets_block_it_clearance_and_completion_revokes_access_with_letters(api):
    client, app, users, headers = api
    people, exit_id = setup_exit(api)
    exit_url = f"/api/exit-requests/{exit_id}"
    assert client.post(f"/api/offboarding/exits/{exit_id}/manager-acceptance", json={"note": "Discussed handover"}, headers=headers["manager"]).status_code == 200
    assert client.patch(exit_url, json={"status": "APPROVED"}, headers=headers["hr"]).status_code == 200
    with app.state.sessions.begin() as db:
        assignment = insert(db, "AssetAssignment", {"assetId": "synthetic-asset", "employeeId": people["employee"]["id"],
                                                    "assignedAt": datetime.now(timezone.utc)})
    clearance = client.get(exit_url + "/clearance", headers=headers["hr"]).json()
    for department in clearance["departments"]:
        department["status"] = "Approved"
        for item in department["items"]:
            item["done"] = True
    blocked = client.patch(exit_url + "/clearance", json={**clearance, "complete": True}, headers=headers["hr"])
    assert blocked.status_code == 409 and "1 asset" in blocked.json()["detail"]
    with app.state.sessions.begin() as db:
        assignments = table(db, "AssetAssignment")
        db.execute(assignments.update().where(assignments.c.id == assignment["id"]).values(returnedAt=datetime.now(timezone.utc)))
    detail_url = f"/api/offboarding/exits/{exit_id}"
    assert client.get(detail_url, headers=headers["hr"]).json()["clearanceComplete"] is False
    assert client.patch(exit_url + "/clearance", json={**clearance, "complete": True}, headers=headers["hr"]).status_code == 200
    detail = client.get(detail_url, headers=headers["hr"]).json()
    assert detail["clearanceComplete"] is True and detail["hasManager"] is True and detail["exit"]["status"] == "IN_PROGRESS"
    assert client.get(detail_url, headers=headers["employee"]).json()["clearanceComplete"] is None
    letter = f"/api/offboarding/exits/{exit_id}/letters/relieving"
    assert client.get(letter, headers=headers["hr"]).status_code == 409
    assert client.get("/api/v1/auth/me", headers=headers["employee"]).status_code == 200
    assert client.patch(exit_url, json={"status": "COMPLETED"}, headers=headers["hr"]).status_code == 200
    # Completion ends employment and the departing employee's login in the same transaction.
    assert client.get("/api/v1/auth/me", headers=headers["employee"]).status_code == 401
    with app.state.sessions() as db:
        assert db.get(User, users["employee"]).active is False
        assert find(db, "Employee", people["employee"]["id"])["status"] == "TERMINATED"
    for kind in ("experience", "relieving"):
        response = client.get(f"/api/offboarding/exits/{exit_id}/letters/{kind}", headers=headers["hr"])
        assert response.status_code == 200 and response.content.startswith(b"%PDF")
        assert response.headers["content-type"] == "application/pdf"
    assert client.get(letter, headers=headers["manager"]).status_code == 403
    assert client.get(f"/api/offboarding/exits/{exit_id}", headers=headers["hr"]).json()["workflow"]["revoked_account_id"] == users["employee"]


def test_exit_of_an_administrator_requires_access_transfer(api):
    client, app, users, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ("ExitRequest", "FnfSettlement", "AssetAssignment"):
            table(db, model).create(db.bind)
        bridge = insert(db, "User", {"auth0Sub": f"local|{users['admin']}", "email": "admin@example.com", "role": "ADMIN"})
        bridge_users = table(db, "Employee")
        db.execute(bridge_users.update().where(bridge_users.c.id == people["other"]["id"]).values(userId=bridge["id"]))
    response = client.post("/api/exit-requests", json={"employeeId": people["other"]["id"], "resignationDate": "2026-10-01",
                           "lastWorkingDate": "2026-10-31", "reason": "Synthetic", "exitType": "Resignation"}, headers=headers["admin"])
    exit_url = "/api/exit-requests/" + response.json()["id"]
    # The administrator resigned themselves, so HR reviews it.
    assert client.patch(exit_url, json={"status": "APPROVED"}, headers=headers["hr"]).status_code == 200
    clearance = client.get(exit_url + "/clearance", headers=headers["hr"]).json()
    for department in clearance["departments"]:
        department["status"] = "Approved"
        for item in department["items"]:
            item["done"] = True
    assert client.patch(exit_url + "/clearance", json={**clearance, "complete": True}, headers=headers["hr"]).status_code == 200
    response = client.patch(exit_url, json={"status": "COMPLETED"}, headers=headers["hr"])
    assert response.status_code == 409 and "administrator" in response.json()["detail"]
    assert client.get("/api/v1/auth/me", headers=headers["admin"]).status_code == 200


def test_notice_shortfall_and_handover_permissions(api):
    client, _, _, headers = api
    _, exit_id = setup_exit(api)
    url = f"/api/offboarding/exits/{exit_id}"
    # Resigned 1 Oct, last day 31 Oct: 30 days served against the 30-day default.
    assert client.get(url, headers=headers["hr"]).json()["notice"] == {"required_days": 30, "served_days": 30, "shortfall_days": 0, "waived": False}
    assert client.put(url + "/notice", json={"days": 60}, headers=headers["manager"]).status_code == 403
    assert client.put(url + "/notice", json={"days": 60}, headers=headers["hr"]).json()["notice"]["shortfall_days"] == 30
    plan = {"tasks": [{"title": "Document the payroll scripts"}, {"title": "Hand over client contacts"}]}
    assert client.put(url + "/handover", json=plan, headers=headers["employee"]).status_code == 403
    tasks = client.put(url + "/handover", json=plan, headers=headers["manager"]).json()["handover"]
    assert [task["done"] for task in tasks] == [False, False] and all(task["id"] for task in tasks)
    ticked = [{**tasks[0], "done": True}, tasks[1]]
    assert client.put(url + "/handover", json={"tasks": ticked}, headers=headers["employee"]).json()["handover"][0]["done"] is True
    renamed = [{**tasks[0], "title": "Something else"}, tasks[1]]
    assert client.put(url + "/handover", json={"tasks": renamed}, headers=headers["employee"]).status_code == 403
