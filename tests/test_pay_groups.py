from datetime import timedelta

from app.core.business_time import company_today
from test_imported_leave_attendance import setup_people
from test_payroll_masters import BASE, STRUCTURE, payroll_managers

IT_STRUCTURE = [
    {"code": "BASIC", "name": "Basic", "kind": "earning", "formula": "GROSS * 0.4"},
    {"code": "HRA", "name": "HRA", "kind": "earning", "formula": "BASIC * 0.5"},
    {"code": "CONVEYANCE", "name": "Conveyance", "kind": "earning", "formula": "1600"},
    {"code": "SPECIAL", "name": "Special allowance", "kind": "earning", "formula": "GROSS - BASIC - HRA - CONVEYANCE"},
]


def setup(api):
    client, app, users, headers = api
    people = setup_people(api)
    maker, _ = payroll_managers(client, app, users, headers)
    for code, name, components in (("STD", "Standard", STRUCTURE), ("IT", "IT employees", IT_STRUCTURE)):
        created = client.post(BASE + "/structures", json={"code": code, "name": name, "effective_from": "2026-01-01", "reason": "Initial",
                                                          "monthly_gross": "50000", "components": components}, headers=maker)
        assert created.status_code == 201, created.text
    with app.state.sessions() as db:
        today = company_today(db)
    # Two employees have a salary amount (CTC); the manager has none yet.
    for role, basis, amount in (("employee", "ctc", "600000"), ("hr", "gross", "50000")):
        saved = client.put(f"{BASE}/employees/{people[role]['id']}/profile", json={"pay_basis": basis, "pay_amount": amount, "reason": "Joining"}, headers=maker)
        assert saved.status_code == 200, saved.text
    groups = {}
    for code, name, structure in (("HYD", "Hyderabad payroll", "STD"), ("BLR", "Bengaluru payroll", "STD"), ("ITP", "IT payroll", "IT")):
        response = client.post(BASE + "/pay-groups", json={"code": code, "name": name, "structure_code": structure, "reason": "Set up"}, headers=maker)
        assert response.status_code == 201, response.text
        groups[code] = response.json()
    return people, maker, groups, today


def test_one_structure_serves_many_pay_groups_and_bulk_add_reports_failures(api):
    client, app, users, headers = api
    people, maker, groups, today = setup(api)
    listing = {group["code"]: group for group in client.get(BASE + "/pay-groups", headers=maker).json()}
    assert listing["HYD"]["structure_code"] == listing["BLR"]["structure_code"] == "STD" and listing["ITP"]["structure_name"] == "IT employees"
    assert client.post(BASE + "/pay-groups", json={"code": "HYD", "name": "Again", "structure_code": "STD", "reason": "Dup"}, headers=maker).status_code == 409
    assert client.post(BASE + "/pay-groups", json={"code": "X", "name": "Bad", "structure_code": "NOPE", "reason": "Bad"}, headers=maker).status_code == 422
    assert client.get(BASE + "/pay-groups", headers=headers["employee"]).status_code == 403

    start = (today - timedelta(days=30)).isoformat()
    hyd = groups["HYD"]["id"]
    ids = [people["employee"]["id"], people["manager"]["id"], people["hr"]["id"]]
    result = client.post(f"{BASE}/pay-groups/{hyd}/members", json={"employee_ids": ids, "start_date": start, "reason": "Payroll go-live"}, headers=maker).json()
    assert {item["employee_id"] for item in result["assigned"]} == {people["employee"]["id"], people["hr"]["id"]}
    assert result["failed"] == [{"employee_id": people["manager"]["id"], "name": "Synthetic manager", "reason": "Enter CTC first"}]
    again = client.post(f"{BASE}/pay-groups/{hyd}/members", json={"employee_ids": [people["employee"]["id"]], "start_date": start, "reason": "Twice"}, headers=maker).json()
    assert again["failed"][0]["reason"] == "Already in Hyderabad payroll — use Transfer"

    detail = client.get(f"{BASE}/pay-groups/{hyd}", headers=maker).json()
    assert detail["group"]["employee_count"] == 2 and {item["state"] for item in detail["members"]} == {"current"}
    profile = client.get(f"{BASE}/employees/{people['employee']['id']}/profile", headers=maker).json()["profile"]
    assert profile["structure_code"] == "STD" and profile["payroll_group"] == "HYD" and profile["pay_amount"] == "600000.00"
    candidates = {row["employee_id"]: row for row in client.get(f"{BASE}/pay-groups/{groups['BLR']['id']}/candidates", headers=maker).json()}
    assert candidates[people["employee"]["id"]]["blocked"] == "Already in Hyderabad payroll — use Transfer"
    assert candidates[people["manager"]["id"]]["blocked"] == "Enter CTC first"
    # Same structure, each employee's own CTC.
    preview = client.get(f"{BASE}/pay-groups/{hyd}/members/{people['employee']['id']}/preview", headers=maker).json()
    assert preview["structure_code"] == "STD" and preview["ctc"] == {"amount": "600000.00", "basis": "ctc"} and preview["annual_ctc"]
    hr_preview = client.get(f"{BASE}/pay-groups/{hyd}/members/{people['hr']['id']}/preview", headers=maker).json()
    assert hr_preview["gross"] == "50000.00"


def test_transfer_and_remove_keep_history_and_profiles_follow(api):
    client, app, users, headers = api
    people, maker, groups, today = setup(api)
    hyd, itp, blr = groups["HYD"]["id"], groups["ITP"]["id"], groups["BLR"]["id"]
    employee, hr = people["employee"]["id"], people["hr"]["id"]
    start = (today - timedelta(days=30)).isoformat()
    client.post(f"{BASE}/pay-groups/{hyd}/members", json={"employee_ids": [employee, hr], "start_date": start, "reason": "Go-live"}, headers=maker)

    transfer = f"{BASE}/pay-groups/{hyd}/members/{employee}/transfer"
    assert client.post(transfer, json={"to_pay_group_id": hyd, "effective_date": today.isoformat(), "reason": "Same"}, headers=maker).status_code == 422
    assert client.post(transfer, json={"to_pay_group_id": itp, "effective_date": start, "reason": "Too early"}, headers=maker).status_code == 422
    moved = client.post(transfer, json={"to_pay_group_id": itp, "effective_date": today.isoformat(), "reason": "Moved to the IT team"}, headers=maker)
    assert moved.status_code == 200, moved.text
    profile = client.get(f"{BASE}/employees/{employee}/profile", headers=maker).json()["profile"]
    assert profile["structure_code"] == "IT" and profile["payroll_group"] == "ITP"
    # While a pay group manages the structure, the profile form cannot change it.
    blocked = client.put(f"{BASE}/employees/{employee}/profile", json={"structure_code": "STD", "reason": "Manual", "expected_version": profile["version"]}, headers=maker)
    assert blocked.status_code == 409 and "Pay groups" in blocked.json()["detail"]
    history = client.get(f"{BASE}/employees/{employee}/pay-groups", headers=maker).json()
    assert history["status"] == "assigned" and history["current"]["pay_group"]["code"] == "ITP"
    old = next(row for row in history["history"] if row["pay_group"]["code"] == "HYD")
    assert old["end_date"] == (today - timedelta(days=1)).isoformat() and old["end_kind"] == "transferred_out" and old["end_reason"] == "Moved to the IT team"

    remove = f"{BASE}/pay-groups/{hyd}/members/{hr}/remove"
    assert client.post(remove, json={"end_date": "2020-01-01", "reason": "Too early"}, headers=maker).status_code == 422
    assert client.post(remove, json={"end_date": (today - timedelta(days=1)).isoformat(), "reason": "Left the payroll"}, headers=maker).status_code == 200
    assert client.post(remove, json={"end_date": today.isoformat(), "reason": "Twice"}, headers=maker).status_code == 404
    hr_history = client.get(f"{BASE}/employees/{hr}/pay-groups", headers=maker).json()
    assert hr_history["status"] == "unassigned" and len(hr_history["history"]) == 1
    hr_profile = client.get(f"{BASE}/employees/{hr}/profile", headers=maker).json()
    assert hr_profile["profile"]["structure_code"] is None and "No salary structure assigned" in hr_profile["warnings"]
    assert hr_profile["profile"]["pay_amount"] == "50000.00"
    detail = client.get(f"{BASE}/pay-groups/{hyd}", headers=maker).json()
    assert detail["members"] == [] and len(detail["history"]) == 2

    # Re-adding after removal works; a group with people cannot be deactivated; an inactive group takes nobody.
    assert client.post(f"{BASE}/pay-groups/{blr}/members", json={"employee_ids": [hr], "start_date": today.isoformat(), "reason": "Back"}, headers=maker).json()["assigned"]
    itp_group = client.get(f"{BASE}/pay-groups/{itp}", headers=maker).json()["group"]
    assert client.patch(f"{BASE}/pay-groups/{itp}", json={"status": "inactive", "reason": "Close", "expected_version": itp_group["version"]}, headers=maker).status_code == 409
    empty = client.get(f"{BASE}/pay-groups/{hyd}", headers=maker).json()["group"]
    closed = client.patch(f"{BASE}/pay-groups/{hyd}", json={"status": "inactive", "reason": "Close", "expected_version": empty["version"]}, headers=maker)
    assert closed.status_code == 200 and closed.json()["status"] == "inactive"
    assert client.post(f"{BASE}/pay-groups/{hyd}/members", json={"employee_ids": [people["manager"]["id"]], "start_date": today.isoformat(), "reason": "Not allowed"}, headers=maker).status_code == 409

    # Changing a group's structure moves its members' profiles with it.
    blr_group = client.get(f"{BASE}/pay-groups/{blr}", headers=maker).json()["group"]
    assert client.patch(f"{BASE}/pay-groups/{blr}", json={"structure_code": "IT", "reason": "BLR uses the IT structure", "expected_version": blr_group["version"]}, headers=maker).status_code == 200
    assert client.get(f"{BASE}/employees/{hr}/profile", headers=maker).json()["profile"]["structure_code"] == "IT"
    events = client.get("/api/v1/audit?action=payroll.pay_group.member_transferred", headers=headers["admin"]).json()
    assert events
