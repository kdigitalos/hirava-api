from app.data.imported import table
from test_imported_leave_attendance import setup_people


def test_settlement_amounts_ownership_and_review_transitions(api):
    client, app, _, headers = api
    people = setup_people(api)
    with app.state.sessions.begin() as db:
        for model in ('ExitRequest', 'FnfSettlement'):
            table(db, model).create(db.bind)
    body = {'employeeId': people['hr']['id'], 'exitDate': '2026-10-31', 'departmentLabel': 'Synthetic', 'netAmount': '1,23,456.78', 'companyPayout': '123456.78'}
    response = client.post('/api/fnf-settlements', json=body, headers=headers['admin'])
    assert response.status_code == 201, response.text
    record = response.json()['settlement']
    assert record['netAmountPaise'] == 12345678
    assert record['netAmountDisplay'] == '₹1,23,456.78'
    url = '/api/fnf-settlements/' + record['id']
    assert client.patch(url, json={'status': 'Approved'}, headers=headers['admin']).status_code == 409
    assert client.patch(url, json={'employeeId': people['other']['id']}, headers=headers['admin']).status_code == 409
    assert client.patch(url, json={'netAmount': 'NaN'}, headers=headers['admin']).status_code == 422
    assert client.patch(url, json={'status': 'Under Review'}, headers=headers['admin']).status_code == 200
    assert client.patch(url, json={'status': 'Approved'}, headers=headers['hr']).status_code == 403
    assert client.patch(url, json={'status': 'Approved'}, headers=headers['admin']).status_code == 200
    assert client.patch(url, json={'netAmount': '100'}, headers=headers['admin']).status_code == 409
    assert client.delete(url, headers=headers['admin']).status_code == 409
    assert client.patch(url, json={'status': 'Completed'}, headers=headers['admin']).status_code == 200
    assert client.patch(url, json={'notes': 'Edited'}, headers=headers['admin']).status_code == 409
    assert client.get(url, headers=headers['employee']).status_code == 403


def test_estimate_prefills_final_salary_leave_encashment_and_asset_reminder(api):
    from datetime import date
    from app.modules.payroll.models import EmployeePayrollProfile, SalaryStructure
    from app.modules.workforce.imported_assets import insert
    client, app, users, headers = api
    people = setup_people(api)
    employee = people['employee']['id']
    components = [dict(code="BASIC", name="Basic", kind="earning", formula="GROSS*0.5"),
                  dict(code="SPECIAL", name="Special", kind="earning", formula="GROSS-BASIC")]
    with app.state.sessions.begin() as db:
        for model in ('LeaveType', 'LeaveBalance', 'AssetAssignment'):
            table(db, model).create(db.bind, checkfirst=True)
        customer = app.state.settings.customer_id
        db.add(SalaryStructure(customer_id=customer, code="STD", name="Standard", effective_from=date(2026, 1, 1),
                               components=components, reason="Test", created_by=users['admin']))
        db.add(EmployeePayrollProfile(customer_id=customer, employee_id=employee, structure_code="STD", pay_basis="gross", pay_amount=60000))
        earned = insert(db, 'LeaveType', {'name': 'Earned Leave', 'daysPerYear': 18})
        sick = insert(db, 'LeaveType', {'name': 'Sick Leave', 'daysPerYear': 6})
        for leave_type, days in ((earned, 10), (sick, 6)):
            insert(db, 'LeaveBalance', {'employeeId': employee, 'leaveTypeId': leave_type['id'], 'year': 2026, 'balanceDays': days})
        insert(db, 'AssetAssignment', {'assetId': 'asset-1', 'employeeId': employee, 'assignedAt': date(2026, 1, 5)})
    result = client.get(f'/api/fnf-settlements/estimate?employeeId={employee}&exitDate=2026-11-15', headers=headers['hr'])
    assert result.status_code == 200, result.text
    body = result.json()
    # 15 of 30 November days of 60,000 gross, and 10 earned-leave days at basic (30,000)/30; sick leave is not encashed.
    assert [line['amount'] for line in body['lines']] == ['30000.00', '10000.00']
    assert body['netAmount'] == '40000.00'
    assert any('asset' in note for note in body['notes'])
    assert client.get(f'/api/fnf-settlements/estimate?employeeId={employee}&exitDate=2026-11-15', headers=headers['employee']).status_code == 403
