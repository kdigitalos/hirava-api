from datetime import date, timedelta

from app.data.imported import find, table
from app.modules.workforce.imported_assets import insert, rows
from test_public_intake import setup_job

BASE = "/api/v1/rms/candidate-offers"


def setup(api):
    client, app, _, headers = api
    alias = int(setup_job(api).split("/")[-2])
    with app.state.sessions.begin() as db:
        for model in ("Employee", "JobTitle", "Department", "OrganizationCompanyProfile"):
            table(db, model).create(db.bind, checkfirst=True)
    response = client.post("/api/candidate", json={"jobOpeningId": alias, "object": [
        {"name": "firstName", "value": "Synthetic"}, {"name": "lastName", "value": "Hire"},
        {"name": "email", "value": "synthetic.hire@example.com"}, {"name": "mobile", "value": "+919000000001"}]},
        headers=headers["recruiter"])
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def stage(client, headers, candidate_id):
    return client.get(f"/api/candidate?id={candidate_id}", headers=headers["recruiter"]).json()["data"]["status"]


def offer_body(candidate_id):
    return {"candidate_id": candidate_id, "designation": "Backend Engineer", "department": "Engineering",
            "annual_ctc": "1200000", "currency": "INR", "joining_date": (date.today() + timedelta(days=30)).isoformat(),
            "terms": "Probation of six months."}


def test_offer_approval_private_acceptance_and_hire(api):
    client, app, users, headers = api
    candidate_id = setup(api)
    # An existing department written differently ("ENGINEERING") still links to the offer's "Engineering".
    with app.state.sessions.begin() as db:
        department_id = insert(db, "Department", {"name": " ENGINEERING "})["id"]
    assert client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"]).status_code == 409
    for value in ("Hired", "Offered"):
        assert client.put(f"/api/candidate?id={candidate_id}", json={"status": value}, headers=headers["recruiter"]).status_code == 422
    assert client.put(f"/api/candidate?id={candidate_id}", json={"status": "Selected"}, headers=headers["recruiter"]).status_code == 200
    created = client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"])
    assert created.status_code == 201, created.text
    offer = created.json()
    assert offer["status"] == "draft" and offer["candidate"]["name"] == "Synthetic Hire"
    assert client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"]).status_code == 409
    url = f"{BASE}/{offer['id']}"
    assert client.post(url + "/send", headers=headers["recruiter"]).status_code == 409
    assert client.get(url + "/letter", headers=headers["recruiter"]).status_code == 409
    assert client.post(url + "/approve", headers=headers["recruiter"]).status_code == 403
    assert client.post(url + "/approve", headers=headers["hr"]).json()["status"] == "approved"
    assert client.get(url + "/letter", headers=headers["recruiter"]).content.startswith(b"%PDF")
    sent = client.post(url + "/send", headers=headers["recruiter"]).json()
    token = sent["response_path"].split("#", 1)[1]
    assert sent["status"] == "sent" and stage(client, headers, candidate_id) == "Offered"
    assert client.put(f"/api/candidate?id={candidate_id}", json={"status": "Selected"}, headers=headers["recruiter"]).status_code == 409
    # The candidate needs no account: the private link is the credential, and only its hash is stored.
    public = f"/api/v1/careers/offer-links/{token}"
    assert client.get(f"/api/v1/careers/offer-links/{'x' * 43}").status_code == 404
    details = client.get(public).json()
    assert details["designation"] == "Backend Engineer" and details["candidate_name"] == "Synthetic Hire"
    assert client.get(public + "/letter").content.startswith(b"%PDF")
    assert client.post(public + "/respond", json={"accept": True, "full_name": "Synthetic Hire"}).json()["status"] == "accepted"
    assert client.post(public + "/respond", json={"accept": False, "full_name": "Synthetic Hire"}).status_code == 409
    assert client.post(url + "/hire", json={"employee_code": "EMP-900"}, headers=headers["recruiter"]).status_code == 403
    hired = client.post(url + "/hire", json={"employee_code": "EMP-900"}, headers=headers["hr"])
    assert hired.status_code == 200, hired.text
    assert hired.json()["status"] == "hired" and stage(client, headers, candidate_id) == "Hired"
    with app.state.sessions() as db:
        employee = find(db, "Employee", hired.json()["employee"]["id"])
        assert (employee["firstName"], employee["lastName"], employee["status"]) == ("Synthetic", "Hire", "PROBATION")
        assert employee["email"] == "synthetic.hire@example.com" and employee["employeeDetails"]["candidateId"] == candidate_id
        # The offered designation becomes the employee's job title even when it did not exist yet.
        assert find(db, "JobTitle", employee["jobTitleId"])["name"] == "Backend Engineer"
        assert employee["departmentId"] == department_id
    assert client.post(url + "/hire", json={"employee_code": "EMP-901"}, headers=headers["hr"]).status_code == 409
    assert client.get(url + "/appointment-letter", headers=headers["recruiter"]).content.startswith(b"%PDF")


def test_declined_and_withdrawn_offers_return_the_pipeline_stage(api):
    client, _, _, headers = api
    candidate_id = setup(api)
    client.put(f"/api/candidate?id={candidate_id}", json={"status": "Selected"}, headers=headers["recruiter"])
    first = client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"]).json()
    client.post(f"{BASE}/{first['id']}/approve", headers=headers["hr"])
    client.post(f"{BASE}/{first['id']}/send", headers=headers["recruiter"])
    withdrawn = client.post(f"{BASE}/{first['id']}/withdraw", json={"reason": "Budget changed"}, headers=headers["recruiter"])
    assert withdrawn.json()["status"] == "withdrawn" and stage(client, headers, candidate_id) == "Selected"
    second = client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"]).json()
    client.post(f"{BASE}/{second['id']}/approve", headers=headers["hr"])
    token = client.post(f"{BASE}/{second['id']}/send", headers=headers["recruiter"]).json()["response_path"].split("#", 1)[1]
    declined = client.post(f"/api/v1/careers/offer-links/{token}/respond", json={"accept": False, "full_name": "Synthetic Hire", "note": "Other offer"})
    assert declined.json()["status"] == "declined" and stage(client, headers, candidate_id) == "Rejected"
    assert client.post(f"{BASE}/{second['id']}/hire", json={"employee_code": "EMP-902"}, headers=headers["hr"]).status_code == 409


def test_public_applicant_tracks_status_without_internal_details(api):
    from test_public_intake import submit
    client, _, _, headers = api
    path = setup_job(api)
    response = submit(client, path, email="tracker@example.com")
    assert response.status_code == 200, response.text
    token = response.json()["status_path"].split("#", 1)[1]
    url = f"/api/v1/careers/offer-links/status/{token}"
    status = client.get(url).json()
    assert status["status"] == "Under review" and set(status) == {"job_title", "applied_on", "candidate_name", "status"}
    candidate_id = client.get("/api/candidate", headers=headers["recruiter"]).json()["data"][0]["id"]
    client.put(f"/api/candidate?id={candidate_id}", json={"status": "Interviewed"}, headers=headers["recruiter"])
    assert client.get(url).json()["status"] == "Interviewing"
    assert client.get(f"/api/v1/careers/offer-links/status/{'y' * 43}").status_code == 404
    # A repeated application does not issue a second link or reveal that the first exists.
    assert "status_path" not in submit(client, path, email="tracker@example.com").json()


def test_candidate_detail_includes_job_title(api):
    client, _, _, headers = api
    candidate_id = setup(api)
    data = client.get(f"/api/candidate?id={candidate_id}", headers=headers["recruiter"]).json()["data"]
    assert data["jobTitle"]


def test_offer_approvers_and_recruiter_are_notified(api):
    client, _, _, headers = api
    candidate_id = setup(api)
    client.put(f"/api/candidate?id={candidate_id}", json={"status": "Selected"}, headers=headers["recruiter"])
    offer = client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"]).json()
    hr_inbox = client.get("/api/v1/notification-inbox", headers=headers["hr"]).json()["items"]
    assert any("offer for Backend Engineer is waiting for approval" in item["message"] for item in hr_inbox)
    assert client.post(f"{BASE}/{offer['id']}/approve", headers=headers["hr"]).status_code == 200
    recruiter_inbox = client.get("/api/v1/notification-inbox", headers=headers["recruiter"]).json()["items"]
    assert any("was approved and can be sent" in item["message"] for item in recruiter_inbox)


def test_hire_starts_onboarding_for_the_new_employee(api):
    client, app, _, headers = api
    candidate_id = setup(api)
    with app.state.sessions.begin() as db:
        for model in ("OnboardingGroup", "OnboardingCandidate", "OnboardingTemplate", "ProbationRecord"):
            table(db, model).create(db.bind, checkfirst=True)
    client.put(f"/api/candidate?id={candidate_id}", json={"status": "Selected"}, headers=headers["recruiter"])
    offer = client.post(BASE, json=offer_body(candidate_id), headers=headers["recruiter"]).json()
    url = f"{BASE}/{offer['id']}"
    client.post(url + "/approve", headers=headers["hr"])
    token = client.post(url + "/send", headers=headers["recruiter"]).json()["response_path"].split("#", 1)[1]
    client.post(f"/api/v1/careers/offer-links/{token}/respond", json={"accept": True, "full_name": "Synthetic Hire"})
    employee = client.post(url + "/hire", json={"employee_code": "EMP-910"}, headers=headers["hr"]).json()["employee"]
    onboarding = client.get("/api/onboarding-candidates", headers=headers["hr"]).json()
    assert [(c["employeeId"], c["email"], c["roleLabel"]) for c in onboarding] == [(employee["id"], "synthetic.hire@example.com", "Backend Engineer")]
    with app.state.sessions.begin() as db:
        probation = rows(db, "ProbationRecord")
    assert [(p["employeeId"], p["status"]) for p in probation] == [(employee["id"], "ACTIVE_PROBATION")]
