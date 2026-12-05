from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

from app.data.imported import table
from app.modules.shifts.service import evaluate
from app.modules.workforce.attendance_time import IST
from app.modules.workforce.imported_assets import insert
from test_imported_leave_attendance import setup_people

BASE = "/api/shifts"
DAY = SimpleNamespace(id="d", code="DAY", name="Day", start_time=time(9), end_time=time(18), break_minutes=60, grace_minutes=15,
                      half_day_minutes=240, overtime_after_minutes=30, weekly_offs=[5, 6], color="#6366F1")
NIGHT = SimpleNamespace(**{**vars(DAY), "id": "n", "code": "NIGHT", "start_time": time(22), "end_time": time(6)})


def ist(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), IST).astimezone(timezone.utc).replace(tzinfo=None)


def test_late_early_overtime_and_night_shift_maths():
    monday = date(2026, 10, 19)
    late = evaluate(DAY, monday, ist(monday, 9, 20), ist(monday, 20))
    assert late["late_minutes"] == 20 and late["early_minutes"] == 0 and late["worked_minutes"] == 580 and late["overtime_minutes"] == 100
    on_time = evaluate(DAY, monday, ist(monday, 9, 10), ist(monday, 18, 10))
    assert on_time["late_minutes"] == 0 and on_time["overtime_minutes"] == 0 and on_time["status"] == "present"
    early = evaluate(DAY, monday, ist(monday, 9), ist(monday, 16))
    assert early["early_minutes"] == 120 and early["status"] == "half_day"
    night = evaluate(NIGHT, monday, ist(monday, 22, 5), ist(monday + timedelta(days=1), 7))
    assert night["late_minutes"] == 0 and night["worked_minutes"] == 475 and night["overtime_minutes"] == 55
    saturday = monday + timedelta(days=5)
    off = evaluate(DAY, saturday, ist(saturday, 10), ist(saturday, 14))
    assert off["weekly_off"] and off["overtime_minutes"] == 240 and off["status"] == "off"
    assert evaluate(DAY, monday, None, None)["status"] == "absent"
    assert evaluate(None, saturday, None, None)["status"] == "off" and evaluate(None, monday, None, None)["status"] == "absent"


def test_roster_attendance_and_overtime_approval(api):
    client, app, users, headers = api
    people = setup_people(api)
    employee = people["employee"]["id"]
    body = {"code": "DAY", "name": "General shift", "start_time": "09:00", "end_time": "18:00"}
    assert client.post(BASE, json=body, headers=headers["manager"]).status_code == 403
    shift = client.post(BASE, json=body, headers=headers["hr"]).json()
    assert shift["working_minutes"] == 480
    assert client.post(BASE, json=body, headers=headers["hr"]).status_code == 409
    worked = date.today() - timedelta(days=2)
    while worked.weekday() >= 5:
        worked -= timedelta(days=1)
    assigned = client.post(BASE + "/assignments", json={"employee_ids": [employee], "shift_id": shift["id"], "start_date": (worked - timedelta(days=5)).isoformat()},
                           headers=headers["hr"])
    assert assigned.status_code == 201, assigned.text
    roster = client.get(BASE + f"/roster?on={worked.isoformat()}&scope=team", headers=headers["manager"]).json()["rows"]
    assert [row["shift"]["code"] for row in roster] == ["DAY"]
    with app.state.sessions.begin() as db:
        insert(db, "AttendanceRecord", {"employeeId": employee, "workDate": datetime.combine(worked, time.min),
                                        "checkIn": ist(worked, 9, 30), "checkOut": ist(worked, 20)})
    days = client.get(BASE + f"/attendance?start={worked.isoformat()}&end={worked.isoformat()}&scope=team", headers=headers["manager"]).json()
    assert days["rows"][0]["late_minutes"] == 30 and days["rows"][0]["overtime_minutes"] == 90 and days["summary"][0]["late_days"] == 1
    assert client.get(BASE + f"/attendance?start={worked.isoformat()}&end={worked.isoformat()}&scope=all", headers=headers["manager"]).status_code == 403

    suggested = client.get(BASE + "/overtime/suggestions", headers=headers["employee"]).json()
    assert {"date": worked.isoformat(), "overtime_minutes": 90} == {key: suggested[0][key] for key in ("date", "overtime_minutes")}
    claim = {"work_date": worked.isoformat(), "minutes": 120, "reason": "Release support"}
    assert client.post(BASE + "/overtime", json=claim, headers=headers["employee"]).status_code == 422
    created = client.post(BASE + "/overtime", json={**claim, "minutes": 90}, headers=headers["employee"])
    assert created.status_code == 201, created.text
    assert client.post(BASE + "/overtime", json={**claim, "minutes": 60}, headers=headers["employee"]).status_code == 409
    assert client.get(BASE + "/overtime/suggestions", headers=headers["employee"]).json() == []
    decision = f"{BASE}/overtime/{created.json()['id']}/decision"
    assert client.post(decision, json={"approve": True}, headers=headers["employee"]).status_code == 403
    rules = client.get("/api/approval-settings", headers=headers["admin"]).json()
    hr_only = {**rules["rules"], "overtime": {"approver": "hr_only"}}
    assert client.put("/api/approval-settings", json={"rules": hr_only, "expected_version": rules["version"], "reason": "Policy"}, headers=headers["admin"]).status_code == 200
    assert client.post(decision, json={"approve": True}, headers=headers["manager"]).status_code == 403
    approved = client.post(decision, json={"approve": True, "minutes": 60, "note": "Capped"}, headers=headers["hr"]).json()
    assert approved["status"] == "approved" and approved["approved_minutes"] == 60
    summary = client.get(BASE + f"/overtime/summary?month={worked:%Y-%m}", headers=headers["hr"]).json()
    assert [(row["employee"]["id"], row["approved_minutes"]) for row in summary] == [(employee, 60)]
    assert client.get(BASE + f"/overtime/summary?month={worked:%Y-%m}", headers=headers["employee"]).status_code == 403
