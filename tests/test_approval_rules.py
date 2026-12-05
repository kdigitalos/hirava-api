from datetime import date, datetime, timedelta

from app.data.imported import table
from app.modules.workforce.attendance_time import IST
from test_claims import act, draft
from test_hr_operations import setup
from test_offboarding import setup_exit

URL = "/api/approval-settings"


def save(client, headers, role="admin", **sections):
    current = client.get(URL, headers=headers[role]).json()
    rules = {section: {**current["rules"][section], **values} for section, values in sections.items()}
    return client.put(URL, json={"rules": {**current["rules"], **rules}, "expected_version": current["version"],
                                 "reason": "Synthetic policy"}, headers=headers[role])


def test_rules_have_safe_defaults_and_only_admins_change_them(api):
    client, _, _, headers = api
    defaults = client.get(URL, headers=headers["employee"]).json()
    assert defaults["version"] is None and defaults["rules"]["leave"]["mode"] == "manager_or_hr"
    assert defaults["rules"]["exits"]["manager_acceptance"] is True
    assert save(client, headers, role="hr", leave={"mode": "hr_only"}).status_code == 403
    assert save(client, headers, leave={"mode": "sometimes"}).status_code == 422
    saved = save(client, headers, leave={"mode": "hr_only"})
    assert saved.status_code == 200 and saved.json()["rules"]["leave"]["mode"] == "hr_only" and saved.json()["version"] == 1
    stale = client.put(URL, json={"rules": saved.json()["rules"], "expected_version": None, "reason": "Stale"}, headers=headers["admin"])
    assert stale.status_code == 409
    events = client.get("/api/v1/audit?action=approval_rules.saved", headers=headers["admin"]).json()
    assert events[0]["details"]["changes"] == {"leave.mode": {"old": "manager_or_hr", "new": "hr_only"}}


def test_leave_two_step_and_hr_only_rules(api):
    client, _, _, headers = api
    setup(api)
    leave_type = client.post("/api/leave-types", json={"name": "Casual", "daysPerYear": 12, "colorHex": "#123456"}, headers=headers["hr"]).json()["id"]

    def request(start, end):
        return client.post("/api/leave-requests", json={"leaveTypeId": leave_type, "startDate": start, "endDate": end, "reason": "Synthetic"},
                           headers=headers["employee"]).json()["id"]

    assert save(client, headers, leave={"mode": "manager_then_hr", "hr_review_above_days": 1}).status_code == 200
    short = request("2026-11-02", "2026-11-02")
    assert client.patch(f"/api/leave-requests/{short}", json={"status": "APPROVED"}, headers=headers["manager"]).json()["status"] == "APPROVED"
    long = request("2026-11-09", "2026-11-11")
    first = client.patch(f"/api/leave-requests/{long}", json={"status": "APPROVED"}, headers=headers["manager"]).json()
    assert first["status"] == "PENDING" and first["managerApproval"]["approvedAt"]
    assert client.patch(f"/api/leave-requests/{long}", json={"status": "APPROVED"}, headers=headers["manager"]).status_code == 409
    assert client.patch(f"/api/leave-requests/{long}", json={"status": "APPROVED"}, headers=headers["hr"]).json()["status"] == "APPROVED"

    assert save(client, headers, leave={"mode": "hr_only"}).status_code == 200
    third = request("2026-11-16", "2026-11-16")
    assert client.patch(f"/api/leave-requests/{third}", json={"status": "APPROVED"}, headers=headers["manager"]).status_code == 403
    assert client.patch(f"/api/leave-requests/{third}", json={"status": "APPROVED"}, headers=headers["hr"]).json()["status"] == "APPROVED"


def test_claim_correction_exit_and_job_change_rules(api):
    client, app, users, headers = api
    people, exit_id = setup_exit(api)
    # Claims: the manager reviews only above the threshold.
    assert save(client, headers, claims={"manager_step": "above_amount", "manager_threshold": 1000}).status_code == 200
    assert act(api, draft(api, amount="500"), "submit")["status"] == "pending"
    assert act(api, draft(api, amount="5000"), "submit")["status"] == "pending_manager"
    assert save(client, headers, claims={"manager_step": "never"}).status_code == 200
    assert act(api, draft(api, amount="5000"), "submit")["status"] == "pending"

    # Attendance corrections: HR only.
    with app.state.sessions.begin() as db:
        table(db, "PublicHoliday").create(db.bind)
    yesterday = (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    created = client.post("/api/hr-operations/attendance-corrections", json={"work_date": yesterday, "check_in": "09:30", "check_out": "18:00",
                          "reason": "Forgot to check out"}, headers=headers["employee"])
    assert created.status_code == 201, created.text
    decision = f"/api/hr-operations/attendance-corrections/{created.json()['id']}/decision"
    assert save(client, headers, attendance_corrections={"approver": "hr_only"}).status_code == 200
    assert client.post(decision, json={"approve": True, "note": "OK"}, headers=headers["manager"]).status_code == 403
    assert client.post(decision, json={"approve": True, "note": "OK"}, headers=headers["hr"]).status_code == 200

    # Resignations: HR may approve without the manager when the rule is off.
    exit_url = f"/api/exit-requests/{exit_id}"
    assert client.patch(exit_url, json={"status": "APPROVED"}, headers=headers["hr"]).status_code == 409
    assert save(client, headers, exits={"manager_acceptance": False}).status_code == 200
    assert client.patch(exit_url, json={"status": "APPROVED"}, headers=headers["hr"]).status_code == 200

    # Job changes: only HR raises them when managers are switched off.
    with app.state.sessions.begin() as db:
        for model in ("Branch", "EmployeeLifecycleEvent"):
            table(db, model).create(db.bind)
    assert save(client, headers, job_changes={"managers_can_raise": False}).status_code == 200
    body = {"employee_id": people["employee"]["id"], "change_type": "transfer", "effective_date": date.today().isoformat(),
            "workLocation": "Pune", "reason": "Team move"}
    assert client.post("/api/job-changes", json=body, headers=headers["manager"]).status_code == 403
    assert client.post("/api/job-changes", json=body, headers=headers["hr"]).status_code == 201
