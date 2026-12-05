"""Zero-copy talent sources: search a client's own repository in place, rank against a job, store nothing."""
from io import BytesIO

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.modules.recruiting.models import JobReference, Requisition
from app.modules.recruiting.public_intake import pipeline_table
from app.modules.resume_library.models import ResumeDocument
from app.modules.talent_sources.connectors import S3Source
from app.modules.talent_sources.models import TalentSource, TalentSourceEvent
from conftest import postgres_test_url
from test_public_intake import setup_job

BASE = "/api/v1/rms/talent-sources"


def pdf(lines):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    out = BytesIO()
    c = canvas.Canvas(out, pagesize=A4)
    for i, line in enumerate(lines):
        c.drawString(40, 800 - i * 18, line)
    c.save()
    return out.getvalue()


def docx(lines):
    from docx import Document
    out = BytesIO()
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    doc.save(out)
    return out.getvalue()


def react_job(api):
    client, app, _, _ = api
    alias = int(setup_job(api).split("/")[-2])
    with app.state.sessions.begin() as db:
        ref = db.get(JobReference, alias)
        req = db.get(Requisition, ref.requisition_id)
        req.job_details = {**(req.job_details or {}), "required_skills": ["React", "TypeScript"], "experience_years": 3, "location": "Hyderabad"}
    return alias


def folder_source(api, tmp_path):
    client, app, _, headers = api
    root = tmp_path / "client-share"
    (root / "2026").mkdir(parents=True)
    (root / "2026" / "Karthik_Rao.pdf").write_bytes(pdf(["Karthik Rao", "karthik.rao@example.com | +91 99000 22001 | Hyderabad",
        "4 years experience", "Skills: React, TypeScript, Next.js", "Built React dashboards in TypeScript for logistics."]))
    (root / "Divya_Menon.docx").write_bytes(docx(["Divya Menon", "divya.menon@example.com | Bengaluru", "3 years experience",
        "Skills: React, CSS, Storybook"]))
    (root / "Java_Dev.txt").write_bytes(b"Arun Kumar\narun@example.com\n6 years experience\nSkills: Java, Spring Boot, Kafka\n")
    (root / "notes.xlsx").write_bytes(b"ignored")
    app.state.settings.talent_source_folder_roots = str(tmp_path)
    created = client.post(BASE, json={"name": "Client share", "kind": "folder", "config": {"path": str(root)}}, headers=headers["admin"])
    assert created.status_code == 201, created.text
    return created.json(), root


def test_folder_source_ranks_in_place_and_stores_nothing(api, tmp_path):
    client, app, _, headers = api
    alias = react_job(api)
    source, root = folder_source(api, tmp_path)
    assert client.post(BASE, json={"name": "x", "kind": "folder", "config": {"path": str(root)}}, headers=headers["recruiter"]).status_code == 403
    tested = client.post(f"{BASE}/{source['id']}/test", headers=headers["admin"]).json()
    assert tested["ok"] and tested["records"] == 3
    response = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]]}, headers=headers["recruiter"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stored"] is False and body["job"]["skills"] == ["React", "TypeScript"]
    # Stage A: the Java-only résumé mentions neither required skill and never reaches scoring.
    names = [r["name"] for r in body["results"]]
    assert names[0] == "Karthik Rao" and "Divya Menon" in names and not any("Arun" in n for n in names)
    top, other = body["results"][0], next(r for r in body["results"] if r["name"] == "Divya Menon")
    assert top["passes_mandatory"] and top["score"] > other["score"]
    assert other["missing_mandatory"] == ["TypeScript"] and not other["passes_mandatory"]
    # Evidence prefers a line describing work over the bare skills list, and skills on one line share a quote.
    assert {k for e in top["evidence"] for k in e["skills"]} == {"React", "TypeScript"}
    assert top["evidence"][0]["quote"] == "Built React dashboards in TypeScript for logistics."
    # Files are filtered by what the résumé says once read: Karthik (4 years) is outside 0-3 years.
    narrow = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]], "max_experience": 3}, headers=headers["recruiter"]).json()
    assert [r["name"] for r in narrow["results"]] == ["Divya Menon"]
    # Zero-copy: nothing about these candidates was saved in Hirava.
    with app.state.sessions() as db:
        assert db.scalar(select(ResumeDocument).limit(1)) is None
        table = pipeline_table(db)
        assert list(db.execute(select(table.c.id).where(table.c.job_opening_id == alias))) == []
        event = db.scalar(select(TalentSourceEvent).where(TalentSourceEvent.action == "searched"))
        assert event.job_id == alias and sorted(event.record_refs) == ["2026/Karthik_Rao.pdf", "Divya_Menon.docx"]
    # A résumé is read on demand; paths outside the source are refused.
    doc = client.get(f"{BASE}/{source['id']}/document", params={"ref": "Divya_Menon.docx"}, headers=headers["recruiter"]).json()
    assert "Storybook" in doc["text"]
    assert client.get(f"{BASE}/{source['id']}/document", params={"ref": "../outside.txt"}, headers=headers["recruiter"]).status_code == 502
    file = client.get(f"{BASE}/{source['id']}/document", params={"ref": "2026/Karthik_Rao.pdf", "download": True}, headers=headers["recruiter"])
    assert file.content.startswith(b"%PDF")
    # Adding to a job is the one copy, made by the recruiter's choice.
    added = client.post(f"{BASE}/{source['id']}/add-to-job", json={"ref": "2026/Karthik_Rao.pdf", "job_id": alias}, headers=headers["recruiter"])
    assert added.status_code == 201, added.text
    assert client.post(f"{BASE}/{source['id']}/add-to-job", json={"ref": "2026/Karthik_Rao.pdf", "job_id": alias}, headers=headers["recruiter"]).status_code == 409
    candidate = client.get(f"/api/candidate?id={added.json()['candidate_id']}", headers=headers["recruiter"]).json()["data"]
    values = {f["name"]: f["value"] for f in candidate["object"]}
    assert values["email"] == "karthik.rao@example.com" and values["source"] == "Talent source: Client share"
    log = client.get(f"{BASE}/activity", headers=headers["admin"]).json()["events"]
    assert {"created", "tested", "searched", "viewed", "downloaded", "added_to_job"} <= {e["action"] for e in log}
    assert client.get(f"{BASE}/activity", headers=headers["recruiter"]).status_code == 403


def test_folder_sources_need_an_allowed_root(api, tmp_path):
    client, app, _, headers = api
    app.state.settings.talent_source_folder_roots = ""
    made = client.post(BASE, json={"name": "Server files", "kind": "folder", "config": {"path": "C:/Windows"}}, headers=headers["admin"]).json()
    result = client.post(f"{BASE}/{made['id']}/test", headers=headers["admin"]).json()
    assert result["ok"] is False and "switched off" in result["message"]
    app.state.settings.talent_source_folder_roots = str(tmp_path / "allowed")
    result = client.post(f"{BASE}/{made['id']}/test", headers=headers["admin"]).json()
    assert result["ok"] is False and "not one of the folders allowed" in result["message"]


@pytest.fixture
def client_table():
    """A client's own candidates table in a separate schema of the test database."""
    from sqlalchemy import create_engine
    url = postgres_test_url()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS client_ats CASCADE"))
        conn.execute(text("CREATE SCHEMA client_ats"))
        conn.execute(text("CREATE TABLE client_ats.people (pid int primary key, full_name text, mail text, skill_list text, "
                          "exp text, city text, cv text, modified timestamptz default now())"))
        conn.execute(text("INSERT INTO client_ats.people VALUES "
                          "(1, 'Neha Kapoor', 'neha@example.com', 'React, TypeScript, Redux', '5 years', 'Hyderabad', 'Led a React and TypeScript team.', now()),"
                          "(2, 'Arjun Mehta', 'arjun@example.com', 'React, JavaScript', '2', 'Pune', 'Junior React developer.', now()),"
                          "(3, 'Old Record', 'old@example.com', 'COBOL', '20', 'Hyderabad', 'Mainframes.', now())"))
    yield make_url(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS client_ats CASCADE"))
    engine.dispose()


def test_postgres_source_filters_at_the_source_read_only(api, client_table):
    client, app, _, headers = api
    alias = react_job(api)
    u = client_table
    config = {"host": u.host, "port": u.port or 5432, "database": u.database, "username": u.username, "schema": "client_ats",
              "table": "people", "sslmode": u.query.get("sslmode", "prefer"),
              **({"ssl_ca_pem": open(u.query["sslrootcert"], encoding="utf-8").read()} if u.query.get("sslrootcert") else {}),
              "mapping": {"id": "pid", "name": "full_name", "email": "mail", "skills": "skill_list", "experience": "exp",
                          "location": "city", "resume_text": "cv", "updated_at": "modified"}}
    made = client.post(BASE, json={"name": "Client ATS", "kind": "postgres", "config": config, "secret": {"password": u.password}},
                       headers=headers["admin"])
    assert made.status_code == 201, made.text
    source = made.json()
    assert "password" not in str(source) and source["has_secret"]
    with app.state.sessions() as db:
        stored = db.get(TalentSource, source["id"])
        assert stored.secret and (u.password or "x") not in stored.secret
    tested = client.post(f"{BASE}/{source['id']}/test", headers=headers["admin"]).json()
    assert tested["ok"] and "skill_list" in tested["columns"]
    bad = client.patch(f"{BASE}/{source['id']}", json={"config": {"mapping": {"id": "pid; DROP TABLE x"}}}, headers=headers["admin"])
    assert bad.status_code == 422
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]], "min_experience": 3},
                       headers=headers["recruiter"]).json()
    # Filtered in the database: Arjun (2 years) and the COBOL record never leave the client's database.
    assert [r["name"] for r in body["results"]] == ["Neha Kapoor"]
    assert body["results"][0]["passes_mandatory"] and body["results"][0]["experience_years"] == 5
    # The session is read-only: a write through the same connection settings is refused.
    from app.modules.talent_sources.connectors import PostgresSource
    conn = PostgresSource(config, {"password": u.password}).connect()
    with pytest.raises(Exception, match="read-only"):
        conn.execute("DELETE FROM client_ats.people")
    conn.close()


class FakeS3:
    def __init__(self, files):
        self.files = files

    def list_objects_v2(self, Bucket, Prefix, MaxKeys, **kwargs):
        return {"Contents": [{"Key": k, "Size": len(v)} for k, v in self.files.items() if k.startswith(Prefix)], "IsTruncated": False}

    def get_object(self, Bucket, Key):
        return {"Body": BytesIO(self.files[Key])}


def test_s3_source_reads_files_on_demand(api, monkeypatch):
    client, app, _, headers = api
    alias = react_job(api)
    files = {"cvs/neha.pdf": pdf(["Neha Kapoor", "neha@example.com", "5 years experience", "React and TypeScript lead"]),
             "cvs/readme.md": b"skip", "other/arjun.txt": b"Arjun React TypeScript"}
    monkeypatch.setattr(S3Source, "client_factory", staticmethod(lambda config, secret: FakeS3(files)))
    made = client.post(BASE, json={"name": "Client bucket", "kind": "s3", "config": {"bucket": "client-cvs", "prefix": "cvs/"},
                                   "secret": {"access_key_id": "AKIAEXAMPLE", "secret_access_key": "example"}}, headers=headers["admin"]).json()
    assert client.post(f"{BASE}/{made['id']}/test", headers=headers["admin"]).json()["records"] == 1
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [made["id"]]}, headers=headers["recruiter"]).json()
    assert [r["name"] for r in body["results"]] == ["Neha Kapoor"]
    assert client.get(f"{BASE}/{made['id']}/document", params={"ref": "other/arjun.txt"}, headers=headers["recruiter"]).status_code == 502
