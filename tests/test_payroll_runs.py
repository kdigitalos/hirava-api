"""Monthly payroll runs: proration, loss of pay, statutory rules, adjustments, maker-checker and employee payslips."""
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import update

from app.data.imported import table
from app.modules.payroll.run_engine import annual_tax, payslip, slab_amount
from app.modules.payroll.statutory import DEFAULTS
from app.modules.workforce.imported_assets import insert
from test_imported_leave_attendance import setup_people
from test_payroll_masters import BASE, STRUCTURE, payroll_managers

RULES = {kind: next(d[4] for d in DEFAULTS if d[0] == kind and (d[2] in (None, "Telangana")) and (kind != "TDS" or d[4]["regime"] == "new"))
         for kind in ("PF", "ESI", "PT", "LWF", "TDS")}
WITH_DEDUCTIONS = [*STRUCTURE,
                   {"code": "EMPLOYEE_PF", "name": "Employee PF", "kind": "deduction", "formula": "MIN(BASIC, 15000) * 0.12", "rounding": "rupee"},
                   {"code": "EMPLOYEE_ESI", "name": "Employee ESI", "kind": "deduction", "formula": "GROSS * 0.0075"},
                   {"code": "PT", "name": "Professional tax", "kind": "deduction", "formula": "200"}]


def profile(**overrides):
    base = dict(pay_basis="gross", pay_amount=Decimal("42800"), pf_applicable=True, pf_wage_mode="ceiling", esi_applicable=True,
                pt_applicable=True, lwf_applicable=True, tds_applicable=True, gender="female")
    return SimpleNamespace(**{**base, **overrides})


def test_proration_loss_of_pay_and_statutory_rules():
    full = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(), structure=None, rules=RULES)
    lines = {line["code"]: line for line in full["lines"]}
    assert full["gross"] == Decimal("42800.00") and full["paid_days"] == 31
    # PF from the rule: 12% of basic capped at the 15,000 wage ceiling; ESI not due above the 21,000 ceiling; Telangana PT 200.
    assert lines["EMPLOYEE_PF"]["amount"] == "1800.00" and lines["EMPLOYER_PF"]["amount"] == "1800.00"
    assert lines["EMPLOYEE_ESI"]["amount"] == "0.00" and "ceiling" in lines["EMPLOYEE_ESI"]["basis"]
    assert lines["PT"]["amount"] == "200.00" and full["deductions"] == Decimal("2000.00")
    assert full["net_pay"] == Decimal("40800.00") and "TDS" not in lines  # 5.1 lakh a year is within the rebate
    lop = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(), structure=None, rules=RULES, lop_days=Decimal(2))
    assert lop["paid_days"] == 29 and lop["gross"] == Decimal("40039.00")  # 42,800 x 29 / 31, to the rupee
    assert sum(Decimal(l["amount"]) for l in lop["lines"] if l["kind"] == "earning") == lop["gross"]
    joiner = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(), structure=None, rules=RULES, hire_date=date(2026, 10, 22))
    assert joiner["employed_days"] == 10 and joiner["paid_days"] == 10 and any("Employed 10 of 31" in w for w in joiner["warnings"])
    # ESI applies at a low gross and rounds up to the next rupee; PF can be switched off per employee.
    low = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(pay_amount=Decimal("18000"), pf_applicable=False),
                  structure=None, rules=RULES)
    low_lines = {line["code"]: line for line in low["lines"]}
    assert low_lines["EMPLOYEE_ESI"]["amount"] == "135.00" and low_lines["EMPLOYEE_PF"]["amount"] == "0.00"
    assert low_lines["PT"]["amount"] == "150.00"
    # December collects Telangana LWF (added although the structure has no LWF line).
    december = {line["code"]: line for line in payslip(period=date(2026, 12, 1), components=WITH_DEDUCTIONS, profile=profile(), structure=None, rules=RULES)["lines"]}
    assert december["LWF"]["amount"] == "2.00" and december["EMPLOYER_LWF"]["amount"] == "5.00"
    # Adjustments change net pay only.
    bonus = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(), structure=None, rules=RULES,
                    adjustments=[{"kind": "earning", "label": "Festival bonus", "amount": "5000", "reason": "Diwali"},
                                 {"kind": "deduction", "label": "Advance recovery", "amount": "1000", "reason": "Salary advance"}])
    assert bonus["net_pay"] == full["net_pay"] + 4000
    # Without approved rules the structure's own formulas apply, and the payslip says so.
    plain = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(), structure=None, rules={})
    assert any("no approved rule" in w for w in plain["warnings"]) and any("no approved tax rule" in w for w in plain["warnings"])


def test_tax_slabs_rebate_and_professional_tax_slabs():
    tds = RULES["TDS"]
    assert annual_tax(tds, Decimal("1200000")) == 0  # rebate up to 12 lakh
    assert annual_tax(tds, Decimal("1225000")) == Decimal("66300")  # 20,000 + 40,000 + 3,750, plus 4% cess
    assert annual_tax(tds, Decimal("2500000")) == Decimal("343200")
    maharashtra = next(d[4] for d in DEFAULTS if d[0] == "PT" and d[2] == "Maharashtra")
    assert slab_amount(maharashtra, Decimal("30000"), "male", 2) == Decimal("300")
    assert slab_amount(maharashtra, Decimal("20000"), "female", 5) == Decimal("0")
    high = payslip(period=date(2026, 10, 1), components=WITH_DEDUCTIONS, profile=profile(pay_amount=Decimal("150000")), structure=None, rules=RULES)
    tds_line = next(line for line in high["lines"] if line["code"] == "TDS")
    expected = (annual_tax(tds, Decimal("150000") * 12 - 75000) / 12).quantize(Decimal("1"))
    assert Decimal(tds_line["amount"]) == expected and "new regime" in tds_line["basis"]


def setup_payroll(api):
    client, app, users, headers = api
    people = setup_people(api)
    maker, checker = payroll_managers(client, app, users, headers)
    assert client.post(BASE + "/structures", json={"code": "STD", "name": "Standard", "effective_from": "2026-04-01", "reason": "Initial",
                       "monthly_gross": "42800", "components": WITH_DEDUCTIONS}, headers=maker).status_code == 201
    with app.state.sessions.begin() as db:
        employees = table(db, "Employee")
        db.execute(update(employees).values(hireDate=datetime(2026, 4, 1)))
        lop = insert(db, "LeaveType", {"name": "Loss of Pay", "daysPerYear": 0})
        insert(db, "LeaveRequest", {"employeeId": people["employee"]["id"], "leaveTypeId": lop["id"], "startDate": datetime(2026, 10, 30),
                                    "endDate": datetime(2026, 11, 2), "status": "APPROVED", "reason": "Personal"})
    body = {"state": "Telangana", "structure_code": "STD", "pay_basis": "gross", "pay_amount": "42800", "pan": "ABCDE1234F", "uan": "100200300400",
            "bank_account": "123456789012", "ifsc": "HDFC0001234", "bank_name": "HDFC Bank", "gender": "female", "reason": "Joining setup"}
    for who in ("employee", "manager"):
        saved = client.put(f"{BASE}/employees/{people[who]['id']}/profile", json=body, headers=maker)
        assert saved.status_code == 200, saved.text
    rules = client.post(BASE + "/rules/load-defaults", headers=maker).json()["rules"]
    for rule in rules:
        if rule["rule_type"] in ("PF", "ESI", "TDS") or (rule["rule_type"] == "PT" and rule["state"] == "Telangana"):
            assert client.post(f"{BASE}/rules/{rule['id']}/approve", json={}, headers=checker).status_code == 200
    return people, maker, checker


def test_payroll_run_maker_checker_and_published_payslips(api):
    client, app, users, headers = api
    people, maker, checker = setup_payroll(api)
    assert client.post(BASE + "/runs", json={"month": "2026-10"}, headers=headers["employee"]).status_code == 403
    created = client.post(BASE + "/runs", json={"month": "2026-10"}, headers=maker)
    assert created.status_code == 201, created.text
    run = created.json()
    slips = {s["employee_id"]: s for s in run["payslips"]}
    mine = slips[people["employee"]["id"]]
    # Approved unpaid leave on 30-31 October is loss of pay for October only.
    assert mine["status"] == "ready" and mine["lop_days_auto"] == 2 and mine["paid_days"] == 29 and mine["gross"] == "40039.00"
    assert mine["payment"]["account"] == "XXXXXXXX9012" and mine["payment"]["pan"] == "XXXXXX234F"
    other = slips[people["other"]["id"]]
    assert other["status"] == "excluded" and other["exclusion_reason"] == "Payroll profile not set up"
    assert run["totals"]["employees"] == 2 and run["totals"]["excluded"] == 2
    assert client.post(BASE + "/runs", json={"month": "2026-10"}, headers=maker).status_code == 409
    # Adjust: a bonus and a loss-of-pay override.
    patched = client.patch(f"{BASE}/runs/{run['id']}/payslips/{mine['id']}", json={"lop_days": 0, "adjustments": [
        {"kind": "earning", "label": "Festival bonus", "amount": "5000", "reason": "Diwali bonus"}]}, headers=maker)
    assert patched.status_code == 200, patched.text
    slip = patched.json()["payslip"]
    assert slip["paid_days"] == 31 and slip["lop_days_manual"] == 0 and Decimal(slip["net_pay"]) == Decimal("40800.00") + 5000
    # Recalculating keeps manual changes.
    again = client.post(f"{BASE}/runs/{run['id']}/recalculate", headers=maker).json()
    assert next(s for s in again["payslips"] if s["id"] == mine["id"])["net_pay"] == slip["net_pay"]
    # Nothing is visible to employees before publishing.
    assert client.get(BASE + "/me/payslips", headers=headers["employee"]).json()["payslips"] == []
    assert client.post(f"{BASE}/runs/{run['id']}/submit", json={}, headers=maker).json()["status"] == "in_review"
    assert client.patch(f"{BASE}/runs/{run['id']}/payslips/{mine['id']}", json={"lop_days": 1}, headers=maker).status_code == 409
    assert client.post(f"{BASE}/runs/{run['id']}/approve", json={}, headers=maker).status_code == 403
    returned = client.post(f"{BASE}/runs/{run['id']}/reject", json={"note": "Check the bonus"}, headers=checker).json()
    assert returned["status"] == "draft" and returned["review_note"] == "Check the bonus"
    client.post(f"{BASE}/runs/{run['id']}/submit", json={}, headers=maker)
    approved = client.post(f"{BASE}/runs/{run['id']}/approve", json={}, headers=checker).json()
    assert approved["status"] == "approved" and not approved["self_approved"]
    register = client.get(f"{BASE}/runs/{run['id']}/register.csv", headers=checker)
    assert register.status_code == 200 and "Basic (earning)" in register.text and "Festival bonus" in register.text
    assert "123456789012" not in register.text and "ABCDE1234F" not in register.text
    published = client.post(f"{BASE}/runs/{run['id']}/publish", headers=checker).json()
    assert published["status"] == "published"
    assert client.post(f"{BASE}/runs/{run['id']}/cancel", json={}, headers=maker).status_code == 409
    own = client.get(BASE + "/me/payslips", headers=headers["employee"]).json()
    assert own["employee_linked"] and [p["label"] for p in own["payslips"]] == ["October 2026"]
    detail = client.get(f"{BASE}/me/payslips/{own['payslips'][0]['id']}", headers=headers["employee"])
    assert detail.status_code == 200 and detail.json()["net_pay"] == slip["net_pay"]
    # Another employee cannot open it.
    manager_slip = next(s for s in published.get("payslips", []) or client.get(f"{BASE}/runs/{run['id']}", headers=checker).json()["payslips"]
                        if s["employee_id"] == people["manager"]["id"])
    assert client.get(f"{BASE}/me/payslips/{manager_slip['id']}", headers=headers["employee"]).status_code == 404
    audit = client.get("/api/v1/audit?action=payroll.run.published", headers=headers["admin"])
    assert audit.status_code == 200 and run["id"] in audit.text


def test_pay_group_runs_do_not_overlap_all_employee_runs(api):
    client, app, users, headers = api
    people, maker, checker = setup_payroll(api)
    group = client.post(BASE + "/pay-groups", json={"code": "ENG", "name": "Engineering", "structure_code": "STD", "reason": "Engineering pay"},
                        headers=maker)
    assert group.status_code == 201, group.text
    group_id = group.json()["id"]
    assert client.post(f"{BASE}/pay-groups/{group_id}/members", json={"employee_ids": [people["employee"]["id"]], "start_date": "2026-04-01",
                       "reason": "Engineer"}, headers=maker).status_code == 200
    run = client.post(BASE + "/runs", json={"month": "2026-11", "pay_group_id": group_id}, headers=maker).json()
    assert run["scope_name"] == "Engineering" and [s["employee_id"] for s in run["payslips"]] == [people["employee"]["id"]]
    assert client.post(BASE + "/runs", json={"month": "2026-11"}, headers=maker).status_code == 409
    assert client.post(f"{BASE}/runs/{run['id']}/cancel", json={"note": "Wrong month"}, headers=maker).json()["status"] == "cancelled"
    assert client.post(BASE + "/runs", json={"month": "2026-11"}, headers=maker).status_code == 201
