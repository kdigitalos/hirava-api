from io import BytesIO

from reportlab.pdfgen import canvas

from test_public_intake import setup_job


def resume_pdf(*lines):
    buffer = BytesIO()
    page = canvas.Canvas(buffer)
    y = 800
    for line in lines:
        page.drawString(60, y, line)
        y -= 18
    page.save()
    return buffer.getvalue()


RAVI = resume_pdf("Ravi Menon", "ravi.menon@example.com | +91 98765 43210 | Hyderabad",
                  "5 years as a backend developer building REST APIs.",
                  "Skills: Python, FastAPI, PostgreSQL, Docker")
NIA = resume_pdf("Nia Thomas", "nia.thomas@example.com", "3 years of Java and Spring Boot work on payments.",
                 "Skills: Java, Spring Boot, Oracle")


def upload(client, headers, content, name="resume.pdf", role="recruiter"):
    return client.post("/api/v1/rms/resumes/upload", headers=headers[role],
                       files={"file": (name, content, "application/pdf")})


def test_upload_extracts_details_and_blocks_duplicates(api):
    client, app, _, headers = api
    response = upload(client, headers, RAVI, "ravi.pdf")
    assert response.status_code == 201, response.text
    doc = response.json()["data"]
    assert doc["name"] == "Ravi Menon"
    assert doc["email"] == "ravi.menon@example.com"
    assert doc["experience_years"] == 5
    assert doc["location"] == "Hyderabad"
    assert {"Python", "FastAPI", "PostgreSQL"} <= set(doc["skills"])
    assert doc["source"] == "upload" and doc["text_status"] == "ok"
    # Same file again, and a different file for the same email, are both refused.
    assert upload(client, headers, RAVI, "again.pdf").status_code == 409
    assert upload(client, headers, resume_pdf("Ravi Menon", "ravi.menon@example.com", "Updated CV text here for the test")).status_code == 409
    assert upload(client, headers, b"not a pdf", "x.pdf").status_code == 422
    assert upload(client, headers, RAVI, "ravi.docx").status_code == 415
    # File is private to staff and streams back as PDF.
    file = client.get(doc["file_url"], headers=headers["hr"])
    assert file.status_code == 200 and file.content.startswith(b"%PDF")
    for role in ("employee", "interviewer", "manager"):
        assert client.get("/api/v1/rms/resumes", headers=headers[role]).status_code == 403
        assert upload(client, headers, NIA, role=role).status_code == 403


def test_search_filters_and_text_search(api):
    client, app, _, headers = api
    upload(client, headers, RAVI, "ravi.pdf")
    upload(client, headers, NIA, "nia.pdf")
    listing = client.get("/api/v1/rms/resumes", headers=headers["recruiter"]).json()
    assert listing["total"] == 2 and listing["counts"]["upload"] == 2
    names = lambda params: [d["name"] for d in client.get("/api/v1/rms/resumes", params=params, headers=headers["recruiter"]).json()["data"]]
    assert names({"skill": "python"}) == ["Ravi Menon"]
    assert names({"q": "payments"}) == ["Nia Thomas"]       # words inside the résumé text
    assert names({"min_exp": 4}) == ["Ravi Menon"]
    assert names({"max_exp": 4}) == ["Nia Thomas"]
    assert names({"q": "nobody-here"}) == []


def test_application_resumes_are_indexed_and_library_resume_added_to_job(api, monkeypatch):
    client, app, _, headers = api
    path = setup_job(api)
    alias = int(path.split("/")[-2])
    applied = client.post(path, data={"name": "Asha Rao", "email": "asha@example.com", "phone": "+91 9876543210", "consent": "on",
                                      "skills": "Python, SQL"}, files={"resume": ("resume.pdf", RAVI, "application/pdf")})
    assert applied.status_code in (200, 201), applied.text
    # The same person cannot be uploaded again once they applied (same file or same email).
    assert upload(client, headers, RAVI, "ravi-again.pdf").status_code == 409
    listing = client.get("/api/v1/rms/resumes", params={"source": "application"}, headers=headers["recruiter"]).json()
    assert listing["total"] == 1
    entry = listing["data"][0]
    assert entry["name"] == "Asha Rao" and entry["skills"] == ["Python", "SQL"]
    assert entry["applications"][0]["job_id"] == alias
    # Application résumés are managed from the candidate, not edited or deleted here.
    assert client.patch(f"/api/v1/rms/resumes/{entry['id']}", json={"name": "X"}, headers=headers["recruiter"]).status_code == 409
    assert client.delete(f"/api/v1/rms/resumes/{entry['id']}", headers=headers["recruiter"]).status_code == 409

    doc = upload(client, headers, NIA, "nia.pdf").json()["data"]
    added = client.post(f"/api/v1/rms/resumes/{doc['id']}/add-to-job", json={"job_id": alias}, headers=headers["recruiter"])
    assert added.status_code == 201, added.text
    candidate_id = added.json()["candidate_id"]
    detail = client.get(f"/api/candidate?id={candidate_id}", headers=headers["hr"]).json()["data"]
    fields = {f["name"]: f["value"] for f in detail["object"]}
    assert fields["email"] == "nia.thomas@example.com" and fields["firstName"] == "Nia"
    # The application's résumé link works through the normal careers résumé route.
    assert client.get(fields["resume"], headers=headers["hr"]).status_code == 200
    assert client.post(f"/api/v1/rms/resumes/{doc['id']}/add-to-job", json={"job_id": alias}, headers=headers["recruiter"]).status_code == 409
    again = client.get("/api/v1/rms/resumes", params={"source": "upload"}, headers=headers["recruiter"]).json()["data"][0]
    assert again["applications"][0]["candidate_id"] == candidate_id

    # Erasing the candidate removes every searchable copy of that résumé.
    erased = client.post(f"/api/v1/rms/data-retention/candidates/{candidate_id}/erase", json={"reason": "Candidate asked"}, headers=headers["hr"])
    assert erased.status_code == 200, erased.text
    remaining = client.get("/api/v1/rms/resumes", params={"q": "nia"}, headers=headers["recruiter"]).json()
    assert remaining["total"] == 0


def test_edit_and_delete_library_resume(api):
    client, app, _, headers = api
    doc = upload(client, headers, resume_pdf("CURRICULUM VITAE", "Contact me at someone", "Some text that is long enough to read"), "cv.pdf").json()["data"]
    assert doc["email"] is None
    assert client.patch(f"/api/v1/rms/resumes/{doc['id']}", json={"email": "bad"}, headers=headers["recruiter"]).status_code == 422
    saved = client.patch(f"/api/v1/rms/resumes/{doc['id']}", json={"name": "Kiran Das", "email": "Kiran@Example.com",
                         "location": "Pune", "experience_years": 2, "skills": ["React", " "]}, headers=headers["recruiter"])
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["email"] == "kiran@example.com" and saved.json()["data"]["skills"] == ["React"]
    assert [d["name"] for d in client.get("/api/v1/rms/resumes", params={"location": "pune"}, headers=headers["hr"]).json()["data"]] == ["Kiran Das"]
    assert client.delete(f"/api/v1/rms/resumes/{doc['id']}", headers=headers["recruiter"]).status_code == 200
    assert client.get(doc["file_url"], headers=headers["hr"]).status_code == 404
    assert f"core/customer-a/resumes/" not in " ".join(k for k in app.state.test_s3_objects if doc["file_url"].split("/")[-2] in k)
