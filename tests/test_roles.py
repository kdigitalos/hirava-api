from app.core.models import User
from app.core.security import issue_token
from app.data.imported import table
from app.modules.workforce.imported_assets import insert
from conftest import get


def fresh_headers(app, user_id):
    # Role changes revoke existing local sessions, so sign the account in again.
    with app.state.sessions() as db:
        return {"Authorization": f"Bearer {issue_token(db.get(User, user_id), app.state.settings)}"}


def set_roles(client, headers, user_id, roles, status=200):
    version = next(u for u in client.get("/api/v1/users", headers=headers["admin"]).json() if u["id"] == user_id)["version"]
    response = client.put(f"/api/v1/users/{user_id}/roles", json={"extra_roles": roles, "expected_version": version},
                          headers=headers["admin"])
    assert response.status_code == status, response.text
    return response.json()


def test_finance_role_is_additive_audited_and_revokes_sessions(api):
    client, app, users, headers = api
    assert client.get("/api/payroll/structures", headers=headers["hr"]).status_code == 403
    assert client.get("/api/payroll/structures", headers=headers["employee"]).status_code == 403
    for role in ("hr", "employee", "recruiter"):
        assert client.put(f"/api/v1/users/{users['admin']}/roles", json={"extra_roles": ["finance"], "expected_version": 1},
                          headers=headers[role]).status_code == 403
    assert set_roles(client, headers, users["employee"], ["finance", "finance", "admin"][:2])["extra_roles"] == ["finance"]
    # The previous session is revoked; the new one carries the employee role plus Finance.
    assert client.get("/api/payroll/structures", headers=headers["employee"]).status_code == 401
    employee = fresh_headers(app, users["employee"])
    assert client.get("/api/payroll/structures", headers=employee).status_code == 200
    me = client.get("/api/v1/auth/me", headers=employee).json()
    assert me["role"] == "employee" and "finance" in me["roles"] and "admin" not in me["roles"]
    # Finance is not HR: HR-only screens stay closed.
    assert client.get("/api/v1/rms/requisitions", headers=employee).status_code == 403
    assert any(e["action"] == "user.roles_changed" and e["details"]["extra_roles"] == ["finance"] for e in get(api, "/audit"))
    set_roles(client, headers, users["employee"], [])
    assert client.get("/api/payroll/structures", headers=fresh_headers(app, users["employee"])).status_code == 403


def test_role_changes_need_another_admin_current_version_and_staff_account(api):
    client, app, users, headers = api
    assert client.put(f"/api/v1/users/{users['admin']}/roles", json={"extra_roles": ["hr"], "expected_version": 1},
                      headers=headers["admin"]).status_code == 409
    assert client.put(f"/api/v1/users/{users['hr']}/roles", json={"extra_roles": ["recruiter"], "expected_version": 99},
                      headers=headers["admin"]).status_code == 409
    assert client.put(f"/api/v1/users/{users['hr']}/roles", json={"extra_roles": ["manager"], "expected_version": 1},
                      headers=headers["admin"]).status_code == 422
    with app.state.sessions.begin() as db:
        candidate = User(customer_id="customer-a", email="candidate@example.com", name="Candidate", role="candidate")
        db.add(candidate)
        db.flush()
        candidate_id = candidate.id
    set_roles(client, headers, candidate_id, ["hr"], status=422)
    # The primary role is never duplicated as an extra role.
    assert set_roles(client, headers, users["hr"], ["hr", "recruiter"])["extra_roles"] == ["recruiter"]
    hr = fresh_headers(app, users["hr"])
    assert client.get("/api/v1/rms/requisitions", headers=hr).status_code == 200


def test_reporting_line_makes_any_staff_member_a_manager_without_a_role_label(api):
    client, app, users, headers = api
    with app.state.sessions.begin() as db:
        for model in ("User", "Employee", "LeaveType", "LeaveRequest", "LeaveBalance"):
            table(db, model).create(db.bind)
        people = {}
        # The interviewer account leads a team; the employee account reports to it.
        for role in ("interviewer", "employee", "admin"):
            bridge = insert(db, "User", {"auth0Sub": f"local|{users[role]}", "email": role + "@example.com", "role": "EMPLOYEE"})
            people[role] = insert(db, "Employee", {"employeeCode": "ROLE-" + role, "firstName": "Synthetic", "lastName": role,
                "status": "ACTIVE", "orgSortOrder": 0, "userId": bridge["id"],
                "reportsToEmployeeId": people["interviewer"]["id"] if role == "employee" else None})
    lead = client.get("/api/v1/auth/me", headers=headers["interviewer"]).json()
    assert {"employee", "manager"} <= set(lead["roles"]) and lead["role"] == "interviewer"
    assert "manager" not in client.get("/api/v1/auth/me", headers=headers["employee"]).json()["roles"]
    # Administrators linked to an employee record also get self-service.
    assert "employee" in client.get("/api/v1/auth/me", headers=headers["admin"]).json()["roles"]
    leave_type = client.post("/api/leave-types", json={"name": "Synthetic leave", "daysPerYear": 12, "colorHex": "#123456"},
                             headers=headers["hr"]).json()["id"]
    request = client.post("/api/leave-requests", json={"leaveTypeId": leave_type, "startDate": "2026-11-02",
                          "endDate": "2026-11-03", "reason": "Synthetic test"}, headers=headers["employee"])
    assert request.status_code == 201, request.text
    assert client.get("/api/leave-requests?scope=team", headers=headers["interviewer"]).json()["pendingTotal"] == 1
    url = "/api/leave-requests/" + request.json()["id"]
    assert client.patch(url, json={"status": "APPROVED"}, headers=headers["interviewer"]).status_code == 200
    # Someone outside the reporting line cannot approve.
    assert client.get("/api/leave-requests?scope=team", headers=headers["employee"]).status_code == 403
