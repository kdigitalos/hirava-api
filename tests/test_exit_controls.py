from sqlalchemy import select

from app.core.models import Notification
from test_offboarding import setup_exit
from test_roles import fresh_headers


def notifications(app, user_id):
    with app.state.sessions() as db:
        return [row.message for row in db.scalars(select(Notification).where(Notification.user_id == user_id))]


def test_resignation_waits_for_manager_and_hr_filing_needs_a_second_approver(api):
    client, app, users, headers = api
    people, exit_id = setup_exit(api)
    # The employee resigned themselves: their manager is told and HR cannot skip the manager.
    assert any("has resigned" in message for message in notifications(app, users["manager"]))
    url = f"/api/exit-requests/{exit_id}"
    blocked = client.patch(url, json={"status": "APPROVED"}, headers=headers["hr"])
    assert blocked.status_code == 409 and "reporting manager" in blocked.json()["detail"]
    assert client.post(f"/api/offboarding/exits/{exit_id}/manager-acceptance", json={"note": "Discussed handover"}, headers=headers["manager"]).status_code == 200
    assert client.patch(url, json={"status": "APPROVED"}, headers=headers["hr"]).status_code == 200

    # HR files an exit for someone else: the employee and manager are told, and HR needs someone else to approve.
    filed = client.post("/api/exit-requests", json={"employeeId": people["employee"]["id"], "exitType": "Termination",
                        "resignationDate": "2026-10-05", "lastWorkingDate": "2026-10-20", "reason": "Synthetic termination"}, headers=headers["hr"])
    assert filed.status_code == 201, filed.text
    second = f"/api/exit-requests/{filed.json()['id']}"
    # A termination is told to the employee in person: the app tells them only once it is approved.
    assert not any("HR has started an exit process for you" in message for message in notifications(app, users["employee"]))
    assert any("HR has started an exit for" in message for message in notifications(app, users["manager"]))
    own = client.patch(second, json={"status": "APPROVED"}, headers=headers["hr"])
    assert own.status_code == 403 and "another HR person" in own.json()["detail"]
    viewer = lambda role: client.get(f"/api/offboarding/exits/{filed.json()['id']}", headers=headers[role]).json()["viewer"]
    assert viewer("hr")["filed_it"] is True and viewer("admin")["filed_it"] is False
    assert client.patch(second, json={"status": "APPROVED"}, headers=headers["admin"]).status_code == 200
    assert any("Your employment ends on 20 Oct 2026" in message for message in notifications(app, users["employee"]))
    detail = client.get(f"/api/offboarding/exits/{filed.json()['id']}", headers=headers["hr"]).json()["workflow"]
    assert detail["initiated_by"] == users["hr"] and detail["initiated_by_hr"] is True and detail["hr_decided_by"] == users["admin"]
    assert detail["self_approved"] is False

    # An administrator who files and approves alone is allowed, but it is recorded.
    third = client.post("/api/exit-requests", json={"employeeId": people["other"]["id"], "exitType": "Contract End",
                        "resignationDate": "2026-10-05", "lastWorkingDate": "2026-10-20", "reason": "Synthetic contract end"}, headers=headers["admin"]).json()
    assert client.patch(f"/api/exit-requests/{third['id']}", json={"status": "APPROVED"}, headers=headers["admin"]).status_code == 200
    assert client.get(f"/api/offboarding/exits/{third['id']}", headers=headers["hr"]).json()["workflow"]["self_approved"] is True


def test_named_owners_sign_their_own_clearance_department(api):
    client, app, users, headers = api
    _, exit_id = setup_exit(api)
    assert client.post(f"/api/offboarding/exits/{exit_id}/manager-acceptance", json={"note": "Discussed handover"}, headers=headers["manager"]).status_code == 200
    assert client.patch(f"/api/exit-requests/{exit_id}", json={"status": "APPROVED"}, headers=headers["hr"]).status_code == 200
    owners = "/api/offboarding/clearance-owners"
    assert client.put(owners, json={"IT": [users["recruiter"]]}, headers=headers["hr"]).status_code == 403
    assert client.put(owners, json={"IT": [users["outsider"] if "outsider" in users else "missing"]}, headers=headers["admin"]).status_code == 422
    saved = client.put(owners, json={"IT": [users["recruiter"]]}, headers=headers["admin"])
    assert saved.status_code == 200 and [p["id"] for p in saved.json()["owners"]["IT"]] == [users["recruiter"]]
    it_owner = fresh_headers(app, users["recruiter"])
    assert "clearance" in client.get("/api/v1/auth/me", headers=it_owner).json()["roles"]

    url = f"/api/exit-requests/{exit_id}/clearance"
    state = client.get(url, headers=headers["hr"]).json()
    assert "IT" not in state["signable"] and set(state["onBehalf"]) == {"Admin", "Finance"} and state["canComplete"] is True
    departments = {department["key"]: department for department in state["departments"]}

    def signed(key):
        department = departments[key]
        return {**department, "status": "Approved", "items": [{**item, "done": True} for item in department["items"]]}

    assert client.patch(url, json={"departments": [signed("IT")]}, headers=headers["hr"]).status_code == 403
    tasks = client.get("/api/offboarding/my-clearances", headers=it_owner).json()
    assert [(task["exitId"], [d["key"] for d in task["departments"]]) for task in tasks] == [(exit_id, ["IT"])]
    assert client.get("/api/offboarding/my-clearances", headers=headers["employee"]).status_code == 403
    assert client.patch(url, json={"departments": [signed("Admin")]}, headers=it_owner).status_code == 403
    it = client.patch(url, json={"departments": [signed("IT")]}, headers=it_owner)
    assert it.status_code == 200, it.text
    assert next(d for d in it.json()["departments"] if d["key"] == "IT")["decidedBy"].endswith("(HR on behalf)") is False
    # HR signs departments without a named owner on their behalf, and that is recorded.
    rest = client.patch(url, json={"departments": [signed("Admin"), signed("Finance"), signed("HR")]}, headers=headers["hr"]).json()
    by = {d["key"]: d["decidedBy"] for d in rest["departments"]}
    assert by["Admin"].endswith("(HR on behalf)") and by["Finance"].endswith("(HR on behalf)") and not by["HR"].endswith("(HR on behalf)")
    # Sending the full form back with untouched departments is fine; only HR marks clearance complete.
    assert client.patch(url, json={"departments": rest["departments"], "complete": True}, headers=it_owner).status_code == 403
    full = [{key: d[key] for key in ("key", "label", "status", "items", "comments", "decidedBy", "decidedAt")} for d in rest["departments"]]
    assert client.patch(url, json={"departments": full, "complete": True}, headers=headers["hr"]).status_code == 200
    assert client.get("/api/offboarding/my-clearances", headers=it_owner).json() == []


def test_employee_withdraws_own_resignation_before_hr_approval(api):
    client, app, users, headers = api
    people, exit_id = setup_exit(api)
    url = f"/api/offboarding/exits/{exit_id}/withdraw"
    assert client.post(url, json={}, headers=headers["manager"]).status_code == 403
    assert client.post(f"/api/offboarding/exits/{exit_id}/manager-acceptance", json={"note": "Discussed"}, headers=headers["manager"]).status_code == 200
    withdrawn = client.post(url, json={"reason": "Decided to stay"}, headers=headers["employee"])
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["exit"]["status"] == "REJECTED" and withdrawn.json()["workflow"]["withdrawn_at"]
    assert any("withdrew their resignation" in message for message in notifications(app, users["manager"]))
    team = client.get("/api/offboarding/team-exits", headers=headers["manager"]).json()
    assert [row["withdrawn"] for row in team if row["id"] == exit_id] == [True]
    assert client.post(url, json={}, headers=headers["employee"]).status_code == 409

    # An exit HR filed, or one HR already approved, cannot be withdrawn by the employee.
    filed = client.post("/api/exit-requests", json={"employeeId": people["employee"]["id"], "exitType": "Termination",
                        "resignationDate": "2026-10-05", "lastWorkingDate": "2026-10-20", "reason": "Synthetic termination"}, headers=headers["hr"]).json()
    assert client.post(f"/api/offboarding/exits/{filed['id']}/withdraw", json={}, headers=headers["employee"]).status_code == 409
