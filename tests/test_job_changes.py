from datetime import date, timedelta
from types import SimpleNamespace

from app.data.imported import find, table
from app.modules.job_changes.service import apply_due
from app.modules.workforce.imported_assets import insert
from test_imported_leave_attendance import setup_people
from test_roles import fresh_headers, set_roles


def company_date():
    # Effective dates are judged on the company's calendar (Asia/Kolkata by default), not the test machine's.
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    return datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata")).date()

BASE = "/api/job-changes"


def setup(api):
    client, app, users, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ("Department", "JobTitle", "Branch", "EmployeeLifecycleEvent", "OrganizationCompanyProfile"):
            table(db, model).create(db.bind)
        senior = insert(db, "JobTitle", {"name": "Senior Engineer"})
        sales = insert(db, "Department", {"name": "Sales"})
    return people, senior["id"], sales["id"]


def test_promotion_needs_second_approver_and_updates_job_history_and_letter(api):
    client, app, users, headers = api
    people, senior, _ = setup(api)
    employee = people["employee"]["id"]
    today = company_date().isoformat()
    body = {"employee_id": employee, "change_type": "promotion", "effective_date": today, "jobTitleId": senior, "reason": "Strong year"}
    assert client.post(BASE, json={**body, "salary": {"pay_amount": "90000"}}, headers=headers["hr"]).status_code == 403
    assert client.post(BASE, json={**body, "jobTitleId": None, "reason": "Nothing"}, headers=headers["hr"]).status_code == 422
    assert client.post(BASE, json=body, headers=headers["employee"]).status_code == 403
    created = client.post(BASE, json=body, headers=headers["hr"])
    assert created.status_code == 201, created.text
    change = created.json()
    assert client.post(BASE, json=body, headers=headers["hr"]).status_code == 409
    assert client.post(f"{BASE}/{change['id']}/approve", json={}, headers=headers["hr"]).status_code == 403
    approved = client.post(f"{BASE}/{change['id']}/approve", json={}, headers=headers["admin"]).json()
    assert approved["status"] == "applied" and approved["changes_named"]["jobTitleId"] == "Senior Engineer"
    with app.state.sessions() as db:
        assert find(db, "Employee", employee)["jobTitleId"] == senior
        events = table(db, "EmployeeLifecycleEvent")
        assert db.execute(events.select().where(events.c.employeeId == employee)).mappings().first()["title"] == "Promotion"
    mine = client.get(BASE + "/mine", headers=headers["employee"]).json()
    assert [row["id"] for row in mine] == [change["id"]]
    letter = client.get(f"{BASE}/{change['id']}/letter", headers=headers["employee"])
    assert letter.status_code == 200 and letter.content.startswith(b"%PDF")
    assert client.get(f"{BASE}/{change['id']}/letter", headers=headers["manager"]).status_code == 404


def test_future_change_waits_for_its_effective_date(api):
    client, app, users, headers = api
    people, _, sales = setup(api)
    employee = people["employee"]["id"]
    later = company_date() + timedelta(days=10)
    change = client.post(BASE, json={"employee_id": employee, "change_type": "transfer", "effective_date": later.isoformat(),
                         "departmentId": sales, "workLocation": "Hyderabad", "reason": "Team move"}, headers=headers["hr"]).json()
    assert client.post(f"{BASE}/{change['id']}/approve", json={"note": "OK"}, headers=headers["admin"]).json()["status"] == "approved"
    with app.state.sessions.begin() as db:
        actor = SimpleNamespace(id=users["admin"], customer_id=app.state.settings.customer_id)
        assert apply_due(db, actor) == 0
        assert apply_due(db, actor, today=later) == 1
    with app.state.sessions() as db:
        record = find(db, "Employee", employee)
        assert record["departmentId"] == sales and record["workLocation"] == "Hyderabad"
    assert client.get(BASE, headers=headers["hr"]).json()[0]["status"] == "applied"


def test_salary_is_hidden_from_hr_and_decided_by_pay_roles(api):
    client, app, users, headers = api
    people, _, _ = setup(api)
    set_roles(client, headers, users["recruiter"], ["finance"])
    finance = fresh_headers(app, users["recruiter"])
    employee = people["employee"]["id"]
    revision = {"employee_id": employee, "change_type": "salary_revision", "effective_date": company_date().isoformat(),
                "salary": {"pay_basis": "gross", "pay_amount": "55000"}, "reason": "Annual increment"}
    created = client.post(BASE, json=revision, headers=finance)
    assert created.status_code == 201, created.text
    change = created.json()
    listed = next(row for row in client.get(BASE, headers=headers["hr"]).json() if row["id"] == change["id"])
    assert listed["salary"] == {"changed": True}
    assert client.post(f"{BASE}/{change['id']}/approve", json={}, headers=headers["hr"]).status_code == 403
    assert client.post(f"{BASE}/{change['id']}/approve", json={}, headers=finance).status_code == 403
    assert client.post(f"{BASE}/{change['id']}/approve", json={}, headers=headers["admin"]).json()["status"] == "applied"
    profile = client.get(f"/api/payroll/employees/{employee}/profile", headers=finance).json()["profile"]
    assert profile["pay_amount"] == "55000.00"
    assert client.get(BASE + "/mine", headers=headers["employee"]).json()[0]["salary"]["pay_amount"] == "55000"


def test_managers_raise_changes_for_their_own_team_only(api):
    client, app, users, headers = api
    people, _, sales = setup(api)
    body = {"change_type": "transfer", "effective_date": company_date().isoformat(), "departmentId": sales, "reason": "Moving to sales"}
    options = client.get(BASE + "/form-options", headers=headers["manager"]).json()
    assert [p["id"] for p in options["people"]] == [people["employee"]["id"]] and options["canSeePay"] is False
    assert [d["name"] for d in options["departments"]] == ["Sales"]
    # HR sees everyone except their own record.
    assert len(client.get(BASE + "/form-options", headers=headers["hr"]).json()["people"]) == 3
    assert client.post(BASE, json={**body, "employee_id": people["other"]["id"]}, headers=headers["manager"]).status_code == 403
    created = client.post(BASE, json={**body, "employee_id": people["employee"]["id"]}, headers=headers["manager"])
    assert created.status_code == 201, created.text
    assert client.post(f"{BASE}/{created.json()['id']}/approve", json={}, headers=headers["manager"]).status_code == 403
    cycle = {"employee_id": people["manager"]["id"], "change_type": "manager_change", "effective_date": company_date().isoformat(),
             "reportsToEmployeeId": people["employee"]["id"], "reason": "Cycle check"}
    assert client.post(BASE, json=cycle, headers=headers["hr"]).status_code == 409
    assert client.post(f"{BASE}/{created.json()['id']}/reject", json={"note": ""}, headers=headers["hr"]).status_code == 422
    assert client.post(f"{BASE}/{created.json()['id']}/reject", json={"note": "Not now"}, headers=headers["hr"]).json()["status"] == "rejected"
