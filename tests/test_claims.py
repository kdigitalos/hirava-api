from conftest import get, post


def draft(api, role="employee", **changes):
    return post(api, "/hrms/claims", {"category": "Travel", "expense_type": "Train", "expense_date": "2026-01-02",
        "amount": "123.45", "currency": "INR", "description": "Client visit", **changes}, role=role)


def act(api, claim, action, role="employee", status=200):
    return post(api, f"/hrms/claims/{claim['id']}/actions", {"action": action, "expected_version": claim["version"],
        "reason": "Reviewed receipt"}, role=role, status=status)


def test_claim_review_and_ownership(api):
    claim = draft(api)
    assert claim["amount"] == "123.45" and claim["status"] == "draft"
    assert get(api, "/hrms/claims?scope=review", role="hr") == []
    get(api, "/hrms/claims?scope=review", role="employee", status=403)
    act(api, claim, "submit", role="manager", status=403)
    pending = act(api, claim, "submit")
    assert pending["status"] == "pending"
    act(api, pending, "approve", status=403)
    act(api, pending, "approve", role="outsider", status=401)
    approved = act(api, pending, "approve", role="hr")
    assert approved["reviewed_by"] == api[2]["hr"]
    act(api, pending, "reject", role="hr", status=409)
    act(api, approved, "withdraw", status=409)
    assert get(api, "/hrms/claims", role="manager") == []
    assert get(api, "/hrms/claims", role="employee")[0]["status"] == "approved"


def test_claim_withdrawal_and_no_self_approval(api):
    claim = draft(api, role="hr")
    pending = act(api, claim, "submit", role="hr")
    act(api, pending, "approve", role="hr", status=403)
    withdrawn = act(api, pending, "withdraw", role="hr")
    assert withdrawn["status"] == "draft"
    client, _, _, headers = api
    body = {"category": "Travel", "expense_type": "Cab", "expense_date": "2026-01-02", "amount": "100",
        "currency": "INR", "description": "Client visit", "expected_version": withdrawn["version"]}
    r = client.patch(f"/api/v1/hrms/claims/{claim['id']}", json=body, headers=headers["hr"])
    assert r.status_code == 200 and r.json()["amount"] == "100.00"
    assert client.patch(f"/api/v1/hrms/claims/{claim['id']}", json=body, headers=headers["hr"]).status_code == 409


def test_claim_input_and_receipt_ownership(api):
    for amount in ["-1", "0", "123.456", "NaN"]:
        post(api, "/hrms/claims", {"category": "Travel", "expense_type": "Cab", "expense_date": "2026-01-02",
            "amount": amount, "currency": "INR", "description": "Receipt"}, role="employee", status=422)
    client, _, _, headers = api
    receipt = client.post("/api/v1/documents?domain=hrms", files={"file": ("receipt.txt", b"synthetic receipt")}, headers=headers["manager"])
    assert receipt.status_code == 201
    assert client.get(f"/api/v1/documents/{receipt.json()['id']}", headers=headers["manager"]).status_code == 200
    assert client.get(f"/api/v1/documents/{receipt.json()['id']}", headers=headers["employee"]).status_code == 404
    post(api, "/hrms/claims", {"category": "Travel", "expense_type": "Cab", "expense_date": "2026-01-02",
        "amount": "10", "currency": "INR", "description": "Receipt", "receipt_id": receipt.json()["id"]}, role="employee", status=403)


def test_claim_goes_manager_then_finance_then_payment(api):
    from test_imported_leave_attendance import setup_people
    from test_roles import fresh_headers, set_roles
    client, app, users, headers = api
    setup_people(api)
    claim = draft(api)
    waiting = act(api, claim, "submit")
    assert waiting["status"] == "pending_manager" and waiting["manager_id"] == users["manager"]
    assert [c["id"] for c in get(api, "/hrms/claims?scope=team", role="manager")] == [claim["id"]]
    assert get(api, "/hrms/claims?scope=team", role="hr") == []
    act(api, waiting, "approve", role="recruiter", status=403)
    with_finance = act(api, waiting, "approve", role="manager")
    assert with_finance["status"] == "pending" and with_finance["manager_reviewed_by"] == users["manager"]
    act(api, with_finance, "approve", role="manager", status=403)
    set_roles(client, headers, users["recruiter"], ["finance"])
    finance = fresh_headers(app, users["recruiter"])
    response = client.post(f"/api/v1/hrms/claims/{claim['id']}/actions", json={"action": "approve",
                           "expected_version": with_finance["version"], "reason": "Within policy"}, headers=finance)
    assert response.status_code == 200, response.text
    approved = response.json()
    assert approved["status"] == "approved"
    act(api, approved, "pay", role="hr", status=403)
    payment = {"action": "pay", "expected_version": approved["version"], "reason": "", "payment_reference": "NEFT-001"}
    assert client.post(f"/api/v1/hrms/claims/{claim['id']}/actions", json={**payment, "payment_reference": ""}, headers=finance).status_code == 422
    paid = client.post(f"/api/v1/hrms/claims/{claim['id']}/actions", json=payment, headers=finance).json()
    assert paid["status"] == "paid" and paid["payment_reference"] == "NEFT-001"
    assert get(api, "/hrms/claims", role="employee")[0]["status"] == "paid"


def test_manager_rejection_ends_the_claim(api):
    from test_imported_leave_attendance import setup_people
    setup_people(api)
    waiting = act(api, draft(api), "submit")
    rejected = act(api, waiting, "reject", role="manager")
    assert rejected["status"] == "rejected"
    act(api, rejected, "approve", role="hr", status=409)



def test_approval_needs_no_reason_but_rejection_does(api):
    pending = act(api, draft(api), "submit")
    reject = {"action": "reject", "expected_version": pending["version"], "reason": ""}
    assert "reason" in str(post(api, f"/hrms/claims/{pending['id']}/actions", reject, role="hr", status=422))
    approve = {"action": "approve", "expected_version": pending["version"], "reason": ""}
    post(api, f"/hrms/claims/{pending['id']}/actions", approve, role="hr", status=200)



def test_finance_hears_about_claims_waiting_for_finance(api):
    from app.core.models import User
    from app.core.security import issue_token
    client, app, _, _ = api
    with app.state.sessions.begin() as db:
        finance = User(customer_id=app.state.settings.customer_id, email="finance@example.com", name="finance", role="finance")
        db.add(finance)
        db.flush()
        auth = {"Authorization": f"Bearer {issue_token(finance, app.state.settings)}"}
    act(api, draft(api), "submit")
    inbox = client.get("/api/v1/notification-inbox", headers=auth).json()["items"]
    assert any("expense claim" in item["message"] for item in inbox)


def test_claims_show_the_employee_name_not_the_login_name(api):
    from test_imported_leave_attendance import setup_people
    setup_people(api)
    draft(api)
    assert get(api, "/hrms/claims", role="employee")[0]["requester_name"] == "Synthetic employee"
