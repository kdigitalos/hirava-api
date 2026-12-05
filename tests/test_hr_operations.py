from datetime import datetime, timedelta

from app.data.imported import find, table
from app.modules.workforce.attendance_time import IST
from app.modules.workforce.imported_assets import insert
from test_imported_leave_attendance import setup_people

BASE = "/api/hr-operations"


def setup(api):
    _, app, _, _ = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ("PublicHoliday", "Announcement", "Department", "JobTitle"):
            table(db, model).create(db.bind)
        insert(db, "Department", {"name": "Engineering"})
    return people


def balance(app, employee_id):
    with app.state.sessions() as db:
        rows = table(db, "LeaveBalance")
        return {row[rows.c.year]: row[rows.c.balanceDays] for row in db.execute(
            rows.select().where(rows.c.employeeId == employee_id)).mappings()}


def test_holidays_reduce_leave_days_and_approval_moves_the_balance(api):
    client, app, _, headers = api
    people = setup(api)
    assert client.post(BASE + "/holidays", json={"name": "Synthetic", "date": "2026-11-04"}, headers=headers["employee"]).status_code == 403
    assert client.post(BASE + "/holidays", json={"name": "Synthetic Day", "date": "2026-11-04"}, headers=headers["hr"]).status_code == 201
    assert client.post(BASE + "/holidays", json={"name": "Duplicate", "date": "2026-11-04"}, headers=headers["hr"]).status_code == 409
    assert [h["date"] for h in client.get(BASE + "/holidays?year=2026", headers=headers["employee"]).json()] == ["2026-11-04"]
    leave_type = client.post("/api/leave-types", json={"name": "Casual", "daysPerYear": 12, "colorHex": "#123456"}, headers=headers["hr"]).json()["id"]
    client.post("/api/leave-balances", json={"employeeId": people["employee"]["id"], "leaveTypeId": leave_type, "year": 2026, "balanceDays": 5},
                headers=headers["hr"])
    # Monday to Friday with one company holiday is four working days.
    week = client.post("/api/leave-requests", json={"leaveTypeId": leave_type, "startDate": "2026-11-02", "endDate": "2026-11-06",
                       "reason": "Synthetic"}, headers=headers["employee"]).json()["id"]
    assert client.patch(f"/api/leave-requests/{week}", json={"status": "APPROVED"}, headers=headers["manager"]).status_code == 200
    assert balance(app, people["employee"]["id"])[2026] == 1
    long = client.post("/api/leave-requests", json={"leaveTypeId": leave_type, "startDate": "2026-11-09", "endDate": "2026-11-10",
                       "reason": "Synthetic"}, headers=headers["employee"]).json()["id"]
    blocked = client.patch(f"/api/leave-requests/{long}", json={"status": "APPROVED"}, headers=headers["manager"])
    assert blocked.status_code == 409 and "Insufficient leave balance" in blocked.json()["detail"]
    assert client.delete(f"/api/leave-requests/{week}", headers=headers["hr"]).json()["status"] == "CANCELLED"
    assert balance(app, people["employee"]["id"])[2026] == 5


def test_monthly_accrual_is_idempotent_and_carry_forward_is_capped(api):
    client, app, _, headers = api
    people = setup(api)
    client.post("/api/leave-types", json={"name": "Earned", "daysPerYear": 18, "colorHex": "#123456"}, headers=headers["hr"])
    assert client.post(BASE + "/leave-accrual/monthly", json={"period": "2026-09"}, headers=headers["manager"]).status_code == 403
    run = client.post(BASE + "/leave-accrual/monthly", json={"period": "2026-09"}, headers=headers["hr"])
    assert run.status_code == 201, run.text
    assert run.json()["employees"] == 4
    assert client.post(BASE + "/leave-accrual/monthly", json={"period": "2026-09"}, headers=headers["hr"]).status_code == 409
    assert client.post(BASE + "/leave-accrual/monthly", json={"period": "2026-10"}, headers=headers["hr"]).status_code == 201
    assert balance(app, people["employee"]["id"])[2026] == 3
    assert client.post(BASE + "/leave-accrual/monthly", json={"period": "2099-01"}, headers=headers["hr"]).status_code == 422
    carried = client.post(BASE + "/leave-accrual/carry-forward", json={"from_year": 2026, "max_days": 2}, headers=headers["hr"])
    assert carried.status_code == 201, carried.text
    assert balance(app, people["employee"]["id"]) == {2026: 3, 2027: 2}
    assert client.post(BASE + "/leave-accrual/carry-forward", json={"from_year": 2026, "max_days": 2}, headers=headers["hr"]).status_code == 409
    assert len(client.get(BASE + "/leave-accrual/runs", headers=headers["hr"]).json()) == 3


def test_attendance_correction_needs_manager_or_hr_and_updates_the_record(api):
    client, app, _, headers = api
    people = setup(api)
    yesterday = (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    future = (datetime.now(IST).date() + timedelta(days=1)).isoformat()
    body = {"work_date": yesterday, "check_in": "09:30", "check_out": "18:15", "reason": "Forgot to check out"}
    assert client.post(BASE + "/attendance-corrections", json={**body, "work_date": future}, headers=headers["employee"]).status_code == 422
    assert client.post(BASE + "/attendance-corrections", json={**body, "check_out": "08:00"}, headers=headers["employee"]).status_code == 422
    created = client.post(BASE + "/attendance-corrections", json=body, headers=headers["employee"])
    assert created.status_code == 201, created.text
    assert client.post(BASE + "/attendance-corrections", json=body, headers=headers["employee"]).status_code == 409
    url = f"{BASE}/attendance-corrections/{created.json()['id']}/decision"
    assert client.post(url, json={"approve": True}, headers=headers["employee"]).status_code == 403
    assert client.get(BASE + "/attendance-corrections?scope=all", headers=headers["employee"]).status_code == 403
    assert [row["status"] for row in client.get(BASE + "/attendance-corrections?scope=team", headers=headers["manager"]).json()] == ["pending"]
    assert client.post(url, json={"approve": False}, headers=headers["manager"]).status_code == 422
    assert client.post(url, json={"approve": True, "note": "Confirmed"}, headers=headers["manager"]).status_code == 200
    assert client.post(url, json={"approve": True}, headers=headers["hr"]).status_code == 409
    with app.state.sessions() as db:
        records = table(db, "AttendanceRecord")
        row = db.execute(records.select().where(records.c.employeeId == people["employee"]["id"])).mappings().one()
        # 09:30 IST is 04:00 UTC; stored instants stay UTC.
        assert (row[records.c.checkIn].hour, row[records.c.checkIn].minute) == (4, 0)


def test_announcements_and_atomic_employee_import(api):
    client, app, _, headers = api
    setup(api)
    assert client.post(BASE + "/announcements", json={"title": "Synthetic news", "body": "Synthetic body"}, headers=headers["employee"]).status_code == 403
    created = client.post(BASE + "/announcements", json={"title": "Synthetic news", "body": "Synthetic body", "tag": "Update"}, headers=headers["hr"])
    assert created.status_code == 201, created.text
    assert client.patch(f"{BASE}/announcements/{created.json()['id']}", json={"isActive": False}, headers=headers["hr"]).json()["isActive"] is False
    # The list uses the same field names as the screen (isActive, publishedAt), not database column names.
    listed = client.get(BASE + "/announcements", headers=headers["hr"]).json()
    assert listed[0]["isActive"] is False and "publishedAt" in listed[0] and "is_active" not in listed[0]
    header = "employeeCode,firstName,lastName,email,phone,hireDate,status,department,jobTitle,reportsToEmployeeCode\n"
    bad = header + "IMP-1,Asha,Rao,asha@example.com,,2026-11-01,ACTIVE,Engineering,,\nIMP-1,Ravi,K,asha@example.com,,bad-date,BOSS,Sales,,MISSING\n"
    response = client.post(BASE + "/employees/import", data={"dry_run": "false"}, files={"file": ("employees.csv", bad, "text/csv")}, headers=headers["hr"])
    assert response.status_code == 422 and len(response.json()["detail"]["rows"]) == 2
    good = header + "IMP-1,Asha,Rao,asha@example.com,,2026-11-01,PROBATION,Engineering,,\nIMP-2,Ravi,Kumar,,,,ACTIVE,,,IMP-1\n"
    preview = client.post(BASE + "/employees/import", files={"file": ("employees.csv", good, "text/csv")}, headers=headers["hr"])
    assert preview.json() == {"valid": True, "employees": 2, "saved": False}
    assert client.post(BASE + "/employees/import", files={"file": ("e.csv", good, "text/csv")}, headers=headers["employee"]).status_code == 403
    saved = client.post(BASE + "/employees/import", data={"dry_run": "false"}, files={"file": ("employees.csv", good, "text/csv")}, headers=headers["hr"])
    assert saved.json()["saved"] is True
    with app.state.sessions() as db:
        employees = table(db, "Employee")
        rows = {row[employees.c.employeeCode]: row for row in db.execute(employees.select().where(employees.c.employeeCode.like("IMP-%"))).mappings()}
        assert rows["IMP-2"][employees.c.reportsToEmployeeId] == rows["IMP-1"][employees.c.id]
        assert find(db, "Employee", rows["IMP-1"][employees.c.id])["status"] == "PROBATION"


def test_report_exports_are_role_scoped_and_spreadsheet_safe(api):
    client, app, _, headers = api
    people = setup(api)
    with app.state.sessions.begin() as db:
        employees = table(db, "Employee")
        db.execute(employees.update().where(employees.c.id == people["other"]["id"]).values(firstName="=HYPERLINK(\"x\")"))
    response = client.get(BASE + "/reports/employees", headers=headers["hr"])
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    body = response.content.decode("utf-8-sig")
    assert body.startswith("Employee code,First name") and "'=HYPERLINK" in body
    assert client.get(BASE + "/reports/employees", headers=headers["employee"]).status_code == 403
    assert client.get(BASE + "/reports/claims", headers=headers["hr"]).status_code == 200
    assert client.get(BASE + "/reports/leave?since=2026-01-01&until=2025-01-01", headers=headers["hr"]).status_code == 422
    assert client.get(BASE + "/reports/attendance", headers=headers["hr"]).status_code == 200


def test_geofenced_self_service_punches_record_location(api):
    client, app, _, headers = api
    setup(api)
    today = datetime.now(IST).date().isoformat()
    office = {"latitude": 17.4401, "longitude": 78.3489}
    # With no work sites, location is optional and recorded when shared.
    assert client.post("/api/attendance-records", json={"workDate": today, "checkIn": "now"}, headers=headers["employee"]).status_code == 200
    assert client.post(BASE + "/work-sites", json={"name": "Hyderabad office", **office, "radius_m": 200}, headers=headers["employee"]).status_code == 403
    site = client.post(BASE + "/work-sites", json={"name": "Hyderabad office", **office, "radius_m": 200}, headers=headers["hr"])
    assert site.status_code == 201, site.text
    punch = {"workDate": today, "checkOut": "now"}
    missing = client.post("/api/attendance-records", json={"workDate": today, "checkIn": "now"}, headers=headers["manager"])
    assert missing.status_code == 422 and "Share your location" in missing.json()["detail"]
    far = client.post("/api/attendance-records", json={**punch, "location": {"latitude": 17.3850, "longitude": 78.4867, "accuracy": 20}}, headers=headers["employee"])
    assert far.status_code == 422 and "from Hyderabad office" in far.json()["detail"]
    near = client.post("/api/attendance-records", json={**punch, "location": {"latitude": 17.4405, "longitude": 78.3491, "accuracy": 15}}, headers=headers["employee"])
    assert near.status_code == 200, near.text
    report = client.get(BASE + "/reports/attendance", headers=headers["hr"]).content.decode("utf-8-sig")
    assert "Check-out location" in report and "Hyderabad office" in report
    # HR corrections are not geo-fenced, and disabling the only site lifts the requirement.
    assert client.patch(f"{BASE}/work-sites/{site.json()['id']}", json={"active": False}, headers=headers["hr"]).json()["active"] is False
    assert client.post("/api/attendance-records", json={"workDate": today, "checkIn": "now"}, headers=headers["manager"]).status_code == 200


def test_hr_punching_their_own_attendance_follows_employee_rules(api):
    """HR and admins are employees too: their own punch uses server time and the work-site radius."""
    client, app, _, headers = api
    people = setup(api)
    today = datetime.now(IST).date().isoformat()
    office = {"latitude": 17.4401, "longitude": 78.3489}
    assert client.post(BASE + "/work-sites", json={"name": "Hyderabad office", **office, "radius_m": 200}, headers=headers["hr"]).status_code == 201
    early = "2026-01-01T03:30:00Z"
    # A typed time and no location are refused for HR's own record, exactly as for any employee.
    missing = client.post("/api/attendance-records", json={"workDate": today, "checkIn": early}, headers=headers["hr"])
    assert missing.status_code == 422 and "Share your location" in missing.json()["detail"]
    own = {"employeeId": people["hr"]["id"], "workDate": today, "checkIn": early}
    far = client.post("/api/attendance-records", json={**own, "location": {"latitude": 17.3850, "longitude": 78.4867, "accuracy": 20}}, headers=headers["hr"])
    assert far.status_code == 422 and "from Hyderabad office" in far.json()["detail"]
    yesterday = (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    assert client.post("/api/attendance-records", json={**own, "workDate": yesterday}, headers=headers["hr"]).status_code == 422
    near = client.post("/api/attendance-records", json={**own, "location": {"latitude": 17.4405, "longitude": 78.3491, "accuracy": 15}}, headers=headers["hr"])
    assert near.status_code == 200, near.text
    assert not near.json()["checkIn"].startswith("2026-01-01")  # server time, not the typed one
    assert client.get("/api/attendance-today", headers=headers["hr"]).json()["checkInTime"]
    # Recording another employee's times stays an HR correction, without location.
    other = client.post("/api/attendance-records", json={"employeeId": people["employee"]["id"], "workDate": yesterday,
                        "checkIn": "2026-01-01T03:30:00Z", "checkOut": "2026-01-01T12:30:00Z"}, headers=headers["hr"])
    assert other.status_code == 200, other.text


def use_proxy_secret(app, secret="proxy-test-secret"):
    from pydantic import SecretStr
    for name in ("settings", "base_settings"):
        if hasattr(app.state, name):
            setattr(app.state, name, getattr(app.state, name).model_copy(update={"proxy_secret": SecretStr(secret)}))
    return lambda ip, key=secret: {"x-hirava-client-ip": ip, "x-hirava-proxy-key": key}


def test_office_network_check_in_rules_and_exemptions(api):
    client, app, _, headers = api
    people = setup(api)
    via = use_proxy_secret(app)
    today = datetime.now(IST).date().isoformat()
    office_ip, home_ip = "49.205.10.4", "106.51.77.20"
    near = {"latitude": 17.4405, "longitude": 78.3491, "accuracy": 15}
    far = {"latitude": 17.3850, "longitude": 78.4867, "accuracy": 20}
    punch = lambda who, ip, location=None, kind="checkIn": client.post("/api/attendance-records", json={
        "workDate": today, kind: "now", **({"location": location} if location else {})}, headers={**headers[who], **via(ip)})
    # HR validates addresses: internal ranges and nonsense are refused; the network can be added later.
    bad = client.post(BASE + "/work-sites", json={"name": "Hyderabad office", "latitude": 17.4401, "longitude": 78.3489, "radius_m": 200,
                      "networks": [{"cidr": "192.168.1.10"}]}, headers=headers["hr"])
    assert bad.status_code == 422 and "internal address" in bad.json()["detail"]
    site = client.post(BASE + "/work-sites", json={"name": "Hyderabad office", "latitude": 17.4401, "longitude": 78.3489, "radius_m": 200},
                       headers=headers["hr"]).json()
    assert client.put(BASE + "/attendance-rule", json={"mode": "network"}, headers=headers["hr"]).status_code == 422  # no network yet
    assert client.put(f"{BASE}/work-sites/{site['id']}/networks", json={"networks": [{"cidr": "not-an-ip"}]}, headers=headers["hr"]).status_code == 422
    assert client.put(f"{BASE}/work-sites/{site['id']}/networks", json={"networks": [{"cidr": office_ip}]}, headers=headers["employee"]).status_code == 403
    saved = client.put(f"{BASE}/work-sites/{site['id']}/networks", json={"networks": [{"cidr": office_ip, "label": "Office Wi-Fi"}]}, headers=headers["hr"])
    assert saved.json()["networks"] == [{"cidr": "49.205.10.4/32", "label": "Office Wi-Fi"}]
    # "Use my current network" reports the address HR is on.
    mine = client.get(BASE + "/my-network", headers={**headers["hr"], **via(office_ip)}).json()
    assert mine == {"ip": office_ip, "public": True, "site": "Hyderabad office"}
    assert client.get(BASE + "/attendance-rule", headers=headers["hr"]).json()["mode"] == "location"

    # Network only: the office network passes without location; any other network is refused even inside the radius.
    rule = client.put(BASE + "/attendance-rule", json={"mode": "network"}, headers=headers["hr"])
    assert rule.status_code == 200 and rule.json()["sites_with_networks"] == 1
    refused = punch("manager", home_ip, near)
    assert refused.status_code == 422 and "office network" in refused.json()["detail"]
    assert punch("employee", office_ip).status_code == 200
    # A caller cannot claim the office address without the proxy's secret.
    forged = client.post("/api/attendance-records", json={"workDate": today, "checkOut": "now"},
                         headers={**headers["employee"], **via(office_ip, key="guess")})
    assert forged.status_code == 422
    # Either: office network OR inside the radius.
    client.put(BASE + "/attendance-rule", json={"mode": "either"}, headers=headers["hr"])
    assert punch("manager", home_ip, near).status_code == 200
    either = punch("hr", home_ip, far)
    assert either.status_code == 422 and "or connect to the office network" in either.json()["detail"]
    # Both: office network AND inside the radius.
    client.put(BASE + "/attendance-rule", json={"mode": "both"}, headers=headers["hr"])
    assert punch("hr", office_ip, far).status_code == 422
    assert punch("hr", home_ip, near).status_code == 422
    assert punch("hr", office_ip, near).status_code == 200
    # Exempt (remote) staff punch from anywhere; the rule lists them by name.
    exempt = client.put(BASE + "/attendance-rule", json={"mode": "both", "exempt_employee_ids": [people["manager"]["id"]]}, headers=headers["hr"]).json()
    assert [e["id"] for e in exempt["exempt"]] == [people["manager"]["id"]]
    assert punch("manager", home_ip, kind="checkOut").status_code == 200
    assert client.put(BASE + "/attendance-rule", json={"mode": "both", "exempt_employee_ids": ["missing"]}, headers=headers["hr"]).status_code == 422
    # The report shows which network each punch came from.
    report = client.get(BASE + "/reports/attendance", headers=headers["hr"]).content.decode("utf-8-sig")
    assert "Check-in network" in report and "Office network (Hyderabad office)" in report and f"Other network {home_ip}" in report
