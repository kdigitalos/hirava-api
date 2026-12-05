from decimal import Decimal

from app.modules.payroll.engine import calculate
from test_imported_leave_attendance import setup_people
from test_roles import fresh_headers, set_roles

BASE = "/api/payroll"
STRUCTURE = [
    {"code": "BASIC", "name": "Basic", "kind": "earning", "formula": "GROSS * 0.5"},
    {"code": "HRA", "name": "HRA", "kind": "earning", "formula": "BASIC * 0.5", "wage": "excluded"},
    {"code": "SPECIAL", "name": "Special allowance", "kind": "earning", "formula": "GROSS - BASIC - HRA", "wage": "excluded"},
    {"code": "EMPLOYER_PF", "name": "Employer PF", "kind": "employer", "formula": "MIN(BASIC, 15000) * 0.12", "rounding": "rupee"},
    {"code": "GRATUITY", "name": "Gratuity provision", "kind": "employer", "formula": "BASIC * 0.0481"},
]


def payroll_managers(client, app, users, headers):
    set_roles(client, headers, users["recruiter"], ["payroll_manager"])
    set_roles(client, headers, users["hr"], ["payroll_manager"])
    return fresh_headers(app, users["recruiter"]), fresh_headers(app, users["hr"])


def test_salary_methods_reconcile():
    by_gross = calculate(STRUCTURE[:3], Decimal("42800"))
    assert [line["amount"] for line in by_gross["lines"]] == ["21400.00", "10700.00", "10700.00"]
    by_ctc = calculate(STRUCTURE, None, basis="ctc", amount=Decimal("600000"))
    gross, monthly_ctc = Decimal(by_ctc["gross"]), Decimal(by_ctc["monthly_ctc"])
    assert monthly_ctc == gross + Decimal(by_ctc["employer_contributions"]) and abs(Decimal(by_ctc["ctc_difference"])) <= Decimal("12")
    by_basic = calculate([{"code": "BASIC", "name": "Basic", "kind": "earning", "formula": "BASIC_INPUT"},
                          {"code": "HRA", "name": "HRA", "kind": "earning", "formula": "BASIC * 0.4", "max_amount": "5000"},
                          {"code": "FOOD", "name": "Meal card", "kind": "benefit", "formula": "2200", "in_ctc": False}], None, basis="basic", amount=Decimal("20000"))
    assert by_basic["gross"] == "25000.00" and by_basic["monthly_ctc"] == "25000.00" and by_basic["benefits"] == "2200.00"


def test_rules_are_versioned_effective_dated_and_need_a_second_approver(api):
    client, app, users, headers = api
    maker, checker = payroll_managers(client, app, users, headers)
    assert client.get(BASE + "/rules", headers=headers["employee"]).status_code == 403
    loaded = client.post(BASE + "/rules/load-defaults", headers=maker).json()
    assert loaded["created"] >= 10 and all(rule["status"] == "draft" for rule in loaded["rules"])
    assert client.post(BASE + "/rules/load-defaults", headers=maker).json()["created"] == 0
    pf = next(rule for rule in loaded["rules"] if rule["rule_type"] == "PF")
    assert client.get(BASE + "/rules/effective?rule_type=PF&on=2026-09-15", headers=maker).status_code == 404
    assert client.post(f"{BASE}/rules/{pf['id']}/approve", json={}, headers=maker).status_code == 403
    approved = client.post(f"{BASE}/rules/{pf['id']}/approve", json={}, headers=checker).json()
    assert approved["status"] == "active" and approved["approved_by"] == users["hr"] and not approved["self_approved"]
    bad = client.post(f"{BASE}/rules/{pf['id']}/revise", json={"params": {**pf["params"], "employee_rate": "120"}, "effective_from": "2026-10-01",
                      "source_reference": "Circular", "change_reason": "Rate change"}, headers=maker)
    assert bad.status_code == 422
    revised = client.post(f"{BASE}/rules/{pf['id']}/revise", json={"params": {**pf["params"], "wage_ceiling": "25000"}, "effective_from": "2026-10-01",
                          "source_reference": "EPFO circular (synthetic)", "change_reason": "Ceiling raised"}, headers=maker).json()
    assert revised["rule_version"] == 2 and revised["status"] == "draft"
    assert client.post(f"{BASE}/rules/{pf['id']}/revise", json={"params": pf["params"], "effective_from": "2026-11-01",
                       "source_reference": "x" * 5, "change_reason": "Second draft"}, headers=maker).status_code == 409
    assert client.post(f"{BASE}/rules/{revised['id']}/approve", json={}, headers=checker).json()["status"] == "active"
    september = client.get(BASE + "/rules/effective?rule_type=PF&on=2026-09-30", headers=maker).json()
    october = client.get(BASE + "/rules/effective?rule_type=PF&on=2026-10-01", headers=maker).json()
    assert september["rule_version"] == 1 and september["effective_to"] == "2026-09-30" and september["params"]["wage_ceiling"] == "15000"
    assert october["rule_version"] == 2 and october["params"]["wage_ceiling"] == "25000"
    assert client.patch(f"{BASE}/rules/{revised['id']}", json={"params": pf["params"], "effective_from": "2026-10-01",
                        "source_reference": "edit", "change_reason": "edit"}, headers=maker).status_code == 409
    telangana = next(rule for rule in loaded["rules"] if rule["rule_key"] == "PT:TELANGANA")
    assert client.post(f"{BASE}/rules/{telangana['id']}/reject", json={"reason": ""}, headers=checker).status_code == 422
    assert client.post(f"{BASE}/rules/{telangana['id']}/reject", json={"reason": "Check slabs"}, headers=checker).json()["status"] == "rejected"
    assert client.post(BASE + "/rules", json={"rule_type": "PT", "name": "No state", "params": telangana["params"], "effective_from": "2026-04-01",
                       "source_reference": "Act", "change_reason": "Missing state"}, headers=maker).status_code == 422
    # An administrator may approve their own draft; the audit flag records it.
    own = client.post(BASE + "/rules", json={"rule_type": "MIN_WAGE", "name": "Telangana skilled", "state": "Telangana", "effective_from": "2026-04-01",
                      "params": {"skill_category": "skilled", "daily_rate": "500"}, "source_reference": "Notification (synthetic)",
                      "change_reason": "Initial"}, headers=headers["admin"]).json()
    assert client.post(f"{BASE}/rules/{own['id']}/approve", json={}, headers=headers["admin"]).json()["self_approved"] is True
    events = client.get("/api/v1/audit?action=payroll.rule.superseded", headers=headers["admin"])
    assert events.status_code == 200 and len(events.json()) == 1


def test_employee_payroll_profile_masks_identity_and_flags_gaps(api):
    client, app, users, headers = api
    people = setup_people(api)
    maker, _ = payroll_managers(client, app, users, headers)
    structure = client.post(BASE + "/structures", json={"code": "STD", "name": "Standard", "effective_from": "2026-04-01", "reason": "Initial",
                            "monthly_gross": "42800", "components": STRUCTURE}, headers=maker)
    assert structure.status_code == 201, structure.text
    employee = people["employee"]["id"]
    url = f"{BASE}/employees/{employee}/profile"
    with app.state.sessions.begin() as db:
        from app.data.imported import table
        from sqlalchemy import update
        from datetime import datetime
        employees = table(db, "Employee")
        db.execute(update(employees).where(employees.c.id == people["employee"]["id"]).values(hireDate=datetime(2026, 4, 1)))
    body = {"state": "Telangana", "structure_code": "STD", "pay_basis": "gross", "pay_amount": "42800", "pan": "ABCDE1234F",
            "bank_account": "123456789012", "ifsc": "HDFC0001234", "bank_name": "HDFC Bank", "gender": "female", "reason": "Joining setup"}
    assert client.put(url, json={**body, "pan": "BAD"}, headers=maker).status_code == 422
    assert client.put(url, json={**body, "structure_code": "NOPE"}, headers=maker).status_code == 422
    assert client.put(url, json=body, headers=headers["employee"]).status_code == 403
    saved = client.put(url, json=body, headers=maker).json()
    assert saved["profile"]["pan"] == "XXXXXX234F" and saved["profile"]["bank_account"] == "XXXXXXXX9012"
    assert "UAN missing" in saved["warnings"] and "PF rule not configured" in saved["warnings"] and "PAN missing" not in saved["warnings"]
    again = client.put(url, json={"uan": "100200300400", "reason": "UAN received", "expected_version": saved["profile"]["version"]}, headers=maker).json()
    assert again["profile"]["pan"] == "XXXXXX234F" and "UAN missing" not in again["warnings"]
    assert client.put(url, json={"uan": "", "reason": "stale", "expected_version": saved["profile"]["version"]}, headers=maker).status_code == 409
    listing = client.get(BASE + "/employees", headers=maker).json()
    row = next(item for item in listing if item["employee_id"] == employee)
    assert row["hire_date"] == "2026-04-01" and row["profile"]["state"] == "Telangana" and "Payroll profile not set up" in next(item for item in listing if item["employee_id"] != employee)["warnings"]
    mine = client.get(BASE + "/me", headers=headers["employee"]).json()
    assert mine["profile"]["bank_account"] == "XXXXXXXX9012" and mine["structure"]["gross"] == "42800.00"
    assert "ABCDE1234F" not in client.get("/api/v1/audit?action=payroll.profile.saved", headers=headers["admin"]).text


def test_fixed_pay_leaves_out_variable_components():
    sales = [
        {"code": "BASIC", "name": "Basic", "kind": "earning", "formula": "GROSS * 0.4"},
        {"code": "HRA", "name": "HRA", "kind": "earning", "formula": "BASIC * 0.5"},
        {"code": "INCENTIVE", "name": "Sales incentive", "kind": "earning", "formula": "GROSS * 0.1", "variable": True},
        {"code": "SPECIAL", "name": "Special allowance", "kind": "earning", "formula": "GROSS - BASIC - HRA - INCENTIVE"},
        {"code": "EMPLOYER_PF", "name": "Employer PF", "kind": "employer", "formula": "MIN(BASIC, 15000) * 0.12", "rounding": "rupee"},
    ]
    by_gross = calculate(sales, Decimal("100000"))
    assert by_gross["monthly_variable"] == "10000.00" and by_gross["monthly_ctc"] == "101800.00" and by_gross["monthly_fixed"] == "91800.00"
    assert by_gross["annual_fixed"] == "1101600.00" and by_gross["annual_gross"] == "1200000.00"
    # Starting from the annual fixed pay gives back the same salary.
    by_fixed = calculate(sales, None, basis="fixed", amount=Decimal("1101600"))
    assert abs(Decimal(by_fixed["gross"]) - Decimal("100000")) <= Decimal("0.05") and abs(Decimal(by_fixed["fixed_difference"])) <= Decimal("12")
    # Without variable components, fixed equals CTC.
    plain = calculate(STRUCTURE, Decimal("42800"))
    assert plain["monthly_fixed"] == plain["monthly_ctc"] and plain["monthly_variable"] == "0.00"


CLIENT_EXAMPLE = [
    {"code": "BASIC", "name": "Basic salary", "kind": "earning", "formula": "GROSS * 40 / 100"},
    {"code": "HRA", "name": "HRA", "kind": "earning", "formula": "BASIC * 50 / 100"},
    {"code": "HEALTH", "name": "Health allowance", "kind": "earning", "formula": "5000"},
    {"code": "CONVEYANCE", "name": "Conveyance", "kind": "earning", "formula": "1600"},
    {"code": "MANAGEMENT", "name": "Management allowance", "kind": "earning", "formula": "3000", "enabled": False},
    {"code": "SPECIAL", "name": "Special allowance", "kind": "earning", "formula": "GROSS - BASIC - HRA - HEALTH - CONVEYANCE - MANAGEMENT"},
    {"code": "EMPLOYER_PF", "name": "Employer PF", "kind": "employer", "formula": "2000"},
    {"code": "EMPLOYEE_PF", "name": "Employee PF", "kind": "deduction", "formula": "MIN(BASIC, 15000) * 12 / 100"},
    {"code": "PT", "name": "Professional tax", "kind": "deduction", "formula": "200"},
    {"code": "INCENTIVE", "name": "Performance incentive", "kind": "variable", "formula": "VARIABLE / 12"},
]


def test_annual_fixed_and_variable_ctc_split_matches_the_client_example():
    from app.modules.payroll.engine import calculate_split, CalculationError
    import pytest
    result = calculate_split(CLIENT_EXAMPLE, annual_ctc=Decimal("1200000"), variable_ctc=Decimal("120000"))
    amounts = {line["code"]: line["amount"] for line in result["lines"]}
    assert amounts["BASIC"] == "35200.00" and amounts["HRA"] == "17600.00" and amounts["SPECIAL"] == "28600.00" and "MANAGEMENT" not in amounts
    assert result["gross"] == "88000.00" and result["monthly_fixed"] == "90000.00" and result["annual_fixed"] == "1080000.00"
    assert result["monthly_variable"] == "10000.00" and result["monthly_ctc"] == "100000.00" and result["annual_ctc"] == "1200000.00"
    assert result["deductions"] == "2000.00" and result["net_take_home"] == "86000.00" and "variable_difference" not in result
    # Annual CTC + Fixed CTC gives the same; a percentage works too.
    assert calculate_split(CLIENT_EXAMPLE, annual_ctc=Decimal("1200000"), fixed_ctc=Decimal("1080000"))["annual_variable"] == "120000.00"
    assert calculate_split(CLIENT_EXAMPLE, annual_ctc=Decimal("1200000"), variable_percent=Decimal("10"))["annual_fixed"] == "1080000.00"
    with pytest.raises(CalculationError, match="must equal Annual CTC"):
        calculate_split(CLIENT_EXAMPLE, annual_ctc=Decimal("1200000"), fixed_ctc=Decimal("1000000"), variable_ctc=Decimal("120000"))
    with pytest.raises(CalculationError, match="cannot be negative"):
        calculate_split(CLIENT_EXAMPLE, annual_ctc=Decimal("1000000"), fixed_ctc=Decimal("1100000"))
    # Variable components that do not add up to the Variable CTC are flagged.
    short = [*CLIENT_EXAMPLE[:-1], {"code": "BONUS", "name": "Bonus", "kind": "variable", "formula": "VARIABLE / 24"}]
    assert calculate_split(short, annual_ctc=Decimal("1200000"), variable_ctc=Decimal("120000"))["variable_difference"] == "60000.00"


def test_split_preview_endpoint_and_disabled_components(api):
    client, app, users, headers = api
    maker, _ = payroll_managers(client, app, users, headers)
    body = {"components": CLIENT_EXAMPLE, "basis": "split", "annual_ctc": "1200000", "variable_ctc": "120000"}
    response = client.post(BASE + "/preview", json=body, headers=maker)
    assert response.status_code == 200, response.text
    assert response.json()["gross"] == "88000.00"
    enabled_management = [{**item, "enabled": True} if item["code"] == "MANAGEMENT" else item for item in CLIENT_EXAMPLE]
    assert client.post(BASE + "/preview", json={**body, "components": enabled_management}, headers=maker).json()["lines"][4]["amount"] == "3000.00"
    assert client.post(BASE + "/preview", json={**body, "fixed_ctc": "1000000"}, headers=maker).status_code == 422
    reserved = [{"code": "FIXED", "name": "Bad", "kind": "earning", "formula": "GROSS"}]
    assert client.post(BASE + "/preview", json={**body, "components": reserved}, headers=maker).status_code == 422
    saved = client.post(BASE + "/structures", json={**body, "code": "SPLIT", "name": "Split", "effective_from": "2026-04-01", "reason": "Client example",
                        "components": [{**item, "calc": {"type": "fixed", "value": "5000", "period": "monthly"}} if item["code"] == "HEALTH" else item for item in CLIENT_EXAMPLE]}, headers=maker)
    assert saved.status_code == 201, saved.text
    assert next(item for item in saved.json()["components"] if item["code"] == "HEALTH")["calc"]["type"] == "fixed"


def test_single_amount_previews_work_with_split_structures():
    by_ctc = calculate(CLIENT_EXAMPLE, None, basis="ctc", amount=Decimal("1200000"))
    assert by_ctc["monthly_variable"] == "0.00" and by_ctc["monthly_ctc"] == "100000.00"
    assert calculate(CLIENT_EXAMPLE, Decimal("88000"))["gross"] == "88000.00"
