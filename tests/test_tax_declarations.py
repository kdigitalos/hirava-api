from test_imported_leave_attendance import setup_people
from test_roles import fresh_headers, set_roles

BASE = "/api/v1/tax-declarations"


def test_declaration_submit_finance_review_and_private_proofs(api):
    client, app, users, headers = api
    setup_people(api)
    year = client.get(BASE + "/sections", headers=headers["employee"]).json()["financial_year"]
    upload = client.post("/api/v1/documents?domain=hrms", files={"file": ("ppf.pdf", b"%PDF-synthetic proof", "application/pdf")},
                         headers=headers["employee"])
    assert upload.status_code == 201, upload.text
    proof = upload.json()["id"]
    foreign = client.post("/api/v1/documents?domain=hrms", files={"file": ("x.pdf", b"%PDF-x", "application/pdf")}, headers=headers["manager"]).json()["id"]
    body = {"financial_year": year, "regime": "old", "items": [
        {"section": "80C", "description": "PPF deposit", "declared": "120000", "proof_document_id": proof},
        {"section": "80C", "description": "Life insurance", "declared": "40000"},
        {"section": "80D", "description": "Health insurance", "declared": "25000"}]}
    bad = {**body, "items": [{"section": "80C", "description": "Not mine", "declared": "100", "proof_document_id": foreign}]}
    assert client.put(BASE + "/mine", json=bad, headers=headers["employee"]).status_code == 403
    saved = client.put(BASE + "/mine", json=body, headers=headers["employee"]).json()
    assert saved["status"] == "draft" and saved["over_limit"] == {"80C": "160000.00"}
    submitted = client.post(f"{BASE}/mine/{saved['id']}/submit", headers=headers["employee"]).json()
    assert submitted["status"] == "submitted"
    assert client.put(BASE + "/mine", json={**body, "expected_version": submitted["version"]}, headers=headers["employee"]).status_code == 409
    assert client.get(BASE, headers=headers["hr"]).status_code == 403
    set_roles(client, headers, users["recruiter"], ["finance"])
    finance = fresh_headers(app, users["recruiter"])
    queue = client.get(BASE, headers=finance).json()
    assert [row["id"] for row in queue] == [saved["id"]] and queue[0]["employee"]["name"]
    proof_url = f"{BASE}/{saved['id']}/proofs/{proof}"
    assert client.get(proof_url, headers=finance).content == b"%PDF-synthetic proof"
    assert client.get(proof_url, headers=headers["hr"]).status_code == 404
    assert client.get(f"{BASE}/{saved['id']}/proofs/{foreign}", headers=finance).status_code == 404
    review = {"action": "return", "note": "", "expected_version": submitted["version"]}
    assert client.post(f"{BASE}/{saved['id']}/review", json=review, headers=finance).status_code == 422
    items = {item["section"] + item["description"]: item["id"] for item in submitted["items"]}
    verified = client.post(f"{BASE}/{saved['id']}/review", json={"action": "verify", "expected_version": submitted["version"],
                           "approved": {items["80CLife insurance"]: "30000", items["80CPPF deposit"]: "999999"}}, headers=finance)
    assert verified.status_code == 422
    verified = client.post(f"{BASE}/{saved['id']}/review", json={"action": "verify", "expected_version": submitted["version"],
                           "approved": {items["80CLife insurance"]: "30000"}, "note": "Insurance receipt covers 30,000"}, headers=finance).json()
    assert verified["status"] == "verified"
    assert {item["description"]: item["approved"] for item in verified["items"]} == {"PPF deposit": "120000.00", "Life insurance": "30000.00", "Health insurance": "25000.00"}
    assert client.get(BASE + "/mine", headers=headers["employee"]).json()[0]["status"] == "verified"
