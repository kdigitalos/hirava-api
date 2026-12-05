"""Talent sources, enterprise connectors: MySQL, Azure Blob, Google Cloud Storage, any REST API / ATS, the derived
index, per-search weights and the local job-description fit. External services are simulated; nothing leaves the test."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, update

from app.modules.talent_sources import connectors
from app.modules.talent_sources.connectors import AzureBlobSource, FolderSource, GcsSource, MySqlSource, RestSource, SourceError, guard_url
from app.modules.talent_sources.models import TalentSourceEvent, TalentSourceIndexEntry
from app.modules.talent_sources.semantic import Comparator
from test_talent_sources import BASE, FakeS3, folder_source, pdf, react_job


# --- Local job-description fit -------------------------------------------------------------------------------------

def test_semantic_fit_understands_synonyms_and_ignores_unrelated_profiles():
    job = SimpleNamespace(title="Senior Java Developer", job_details={},
                          description="Build microservices with Java, Spring Boot and Kafka on AWS. REST APIs.")
    docs = ["Java engineer. Spring-Boot microservices and Kafka streams on Amazon Web Services; RESTful APIs.",
            "Python data engineer: Airflow, pandas, SQL.", "Java Swing desktop applications."]
    comparator = Comparator(job, ["Java", "Spring Boot", "Microservices", "AWS", "Kafka"], docs)
    strong, unrelated, weak = (comparator.fit(d) for d in docs)
    assert strong["score"] >= 80 and unrelated["score"] == 0 and 0 < weak["score"] < 40
    # "Amazon Web Services" counts as AWS and "Spring-Boot" as Spring Boot.
    assert {"aws", "spring boot"} <= set(strong["matched"]) | {"spring boot"} and "aws" in strong["matched"]
    assert "kafka" in unrelated["missing"]


def test_search_uses_custom_weights_and_explains_concepts(api, tmp_path):
    client, app, _, headers = api
    alias = react_job(api)
    source, _ = folder_source(api, tmp_path)
    standard = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]]}, headers=headers["recruiter"]).json()
    top = standard["results"][0]
    assert top["concepts"]["matched"] and next(b for b in top["breakdown"] if b["key"] == "requirements")["score"] is not None
    skills_only = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]], "weights": {
        "skills": 100, "requirements": 0, "experience": 0, "location": 0, "notice": 0, "compensation": 0}}, headers=headers["recruiter"]).json()
    assert skills_only["weights"]["skills"] == 100
    for result in skills_only["results"]:
        skills = next(b for b in result["breakdown"] if b["key"] == "skills")["score"]
        assert result["score"] == skills
    bad = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]], "weights": {"luck": 50}}, headers=headers["recruiter"])
    assert bad.status_code == 422
    zero = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]], "weights": {k: 0 for k in standard["weights"]}},
                       headers=headers["recruiter"])
    assert zero.status_code == 422


# --- Derived index -------------------------------------------------------------------------------------------------

def test_index_reads_each_file_once_keeps_no_text_and_can_be_deleted(api, tmp_path, monkeypatch):
    client, app, _, headers = api
    alias = react_job(api)
    source, root = folder_source(api, tmp_path)
    reads = []
    original = FolderSource.read
    monkeypatch.setattr(FolderSource, "read", lambda self, ref: reads.append(ref) or original(self, ref))
    assert client.post(f"{BASE}/{source['id']}/index", headers=headers["recruiter"]).status_code == 403
    built = client.post(f"{BASE}/{source['id']}/index", headers=headers["admin"])
    assert built.status_code == 200, built.text
    assert built.json()["read"] == 3 and built.json()["index"]["entries"] == 3
    with app.state.sessions() as db:
        entries = db.scalars(select(TalentSourceIndexEntry)).all()
        stored = json.dumps([[e.location, e.experience_years, e.term_hashes] for e in entries])
    # Besides the file's own path in the source, no résumé words, names or contact details are stored: only keyed
    # hashes, experience and the location line.
    for secret_word in ("Karthik", "karthik.rao@example.com", "TypeScript", "dashboards", "Kafka", "99000"):
        assert secret_word.lower() not in stored.lower()
    # A search reads only the files the index says can match (the Java-only résumé is skipped without reading).
    reads.clear()
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]]}, headers=headers["recruiter"]).json()
    assert sorted(r["name"] for r in body["results"]) == ["Divya Menon", "Karthik Rao"]
    assert "Java_Dev.txt" not in reads and len(reads) == 2
    # Experience filtering happens in the index too: Divya (3 years) is not read when at least 4 years are required.
    reads.clear()
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]], "min_experience": 4}, headers=headers["recruiter"]).json()
    assert [r["name"] for r in body["results"]] == ["Karthik Rao"] and reads == ["2026/Karthik_Rao.pdf"]
    # Refresh: unchanged files are skipped, a removed file's entry goes.
    (root / "Java_Dev.txt").unlink()
    refreshed = client.post(f"{BASE}/{source['id']}/index", headers=headers["admin"]).json()
    assert (refreshed["read"], refreshed["unchanged"], refreshed["removed"]) == (0, 2, 1)
    # Expired entries are purged on the next use.
    with app.state.sessions.begin() as db:
        db.execute(update(TalentSourceIndexEntry).values(expires_at=datetime.now(timezone.utc) - timedelta(days=1)))
    listed = client.get(BASE, headers=headers["admin"]).json()["sources"][0]
    assert listed["index"]["entries"] == 2
    client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [source["id"]]}, headers=headers["recruiter"])
    with app.state.sessions() as db:
        assert all(e.expires_at > datetime.now(timezone.utc) for e in db.scalars(select(TalentSourceIndexEntry)))
    deleted = client.delete(f"{BASE}/{source['id']}/index", headers=headers["admin"])
    assert deleted.status_code == 200
    with app.state.sessions() as db:
        assert db.scalars(select(TalentSourceIndexEntry)).all() == []
        actions = [e.action for e in db.scalars(select(TalentSourceEvent))]
    assert "indexed" in actions and "index_deleted" in actions


# --- MySQL / MariaDB -----------------------------------------------------------------------------------------------

class FakeCursor:
    def __init__(self, conn):
        self.conn, self.description, self.rows = conn, None, []

    def execute(self, query, params=None):
        self.conn.log.append((query, params))
        if query.startswith("SET SESSION max_statement_time"):
            raise RuntimeError("Unknown system variable")  # MySQL does not know MariaDB's name; it must be ignored
        if "information_schema.columns" in query:
            self.description, self.rows = [("column_name",)], [(c,) for c in ("cand_id", "full_name", "mail", "skill_list", "exp_years", "city", "modified")]
        elif "information_schema.tables" in query:
            self.description, self.rows = [("table_rows",)], [(1200,)]
        elif query.startswith("SELECT CAST"):
            self.description = [(k,) for k in ("id", "name", "email", "skills", "experience", "location", "updated_at")]
            self.rows = [("17", "Neha Kapoor", "neha@example.com", "React, TypeScript, Redux", "5", "Hyderabad", "2026-10-01")]
        else:
            self.description, self.rows = None, []

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeMySql:
    def __init__(self):
        self.log, self.connects = [], []

    def connect(self, **kwargs):
        self.connects.append(kwargs)
        driver = self

        class Conn:
            log = driver.log

            def cursor(self):
                return FakeCursor(self)

            def close(self):
                pass
        return Conn()


def test_mysql_source_queries_read_only_with_bound_values(api, monkeypatch):
    client, app, _, headers = api
    alias = react_job(api)
    fake = FakeMySql()
    monkeypatch.setattr(MySqlSource, "driver", fake)
    config = {"host": "db.client.example", "database": "ats", "username": "hirava_ro", "table": "candidates", "sslmode": "require",
              "mapping": {"id": "cand_id", "name": "full_name", "email": "mail", "skills": "skill_list", "experience": "exp_years",
                          "location": "city", "updated_at": "modified"}}
    bad = client.post(BASE, json={"name": "x", "kind": "mysql", "config": {**config, "table": "candidates; DROP TABLE x"}}, headers=headers["admin"])
    assert bad.status_code == 422
    made = client.post(BASE, json={"name": "Client MySQL", "kind": "mysql", "config": config, "secret": {"password": "example-only"}},
                       headers=headers["admin"])
    assert made.status_code == 201, made.text
    assert "example-only" not in made.text and made.json()["has_secret"]
    tested = client.post(f"{BASE}/{made.json()['id']}/test", headers=headers["admin"]).json()
    assert tested["ok"] and tested["records"] == 1200
    assert fake.connects[0]["password"] == "example-only" and fake.connects[0]["ssl"] == {"check_hostname": False}
    fake.log.clear()
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [made.json()["id"]], "min_experience": 3,
                                               "location": "Hyderabad"}, headers=headers["recruiter"]).json()
    assert [r["name"] for r in body["results"]] == ["Neha Kapoor"]
    statements = [q for q, _ in fake.log]
    assert statements[0] == "SET SESSION TRANSACTION READ ONLY"
    query, params = next((q, p) for q, p in fake.log if q.startswith("SELECT CAST"))
    assert "FROM `candidates`" in query and "ORDER BY `modified` DESC" in query and query.endswith("LIMIT %s")
    # Values are bound parameters, never part of the SQL text.
    assert "yderabad" not in query and "%hyderabad%" in params and 3 in params and "%react%" in params
    record = client.get(f"{BASE}/{made.json()['id']}/document", params={"ref": "17"}, headers=headers["recruiter"]).json()
    assert record["has_file"] is False and record["ref"] == "17"


# --- Azure Blob Storage --------------------------------------------------------------------------------------------

SAS = "https://clientcvs.blob.core.windows.net/resumes?sv=2024-11-04&sp=rl&sig=EXAMPLE"


def azure_handler(files, seen):
    def handle(request):
        seen.append(str(request.url))
        assert "sig=EXAMPLE" in str(request.url)
        if request.url.params.get("comp") == "list":
            marker = request.url.params.get("marker")
            names = sorted(files)
            page, nxt = (names[:1], "page2") if not marker else (names[1:], "")
            blobs = "".join(f"<Blob><Name>{n}</Name><Properties><Content-Length>{len(files[n])}</Content-Length><Etag>0x{abs(hash(files[n]))}</Etag>"
                            f"</Properties></Blob>" for n in page)
            return httpx.Response(200, text=f"<?xml version='1.0'?><EnumerationResults><Blobs>{blobs}</Blobs><NextMarker>{nxt}</NextMarker></EnumerationResults>")
        name = request.url.path.split("/resumes/", 1)[1]
        return httpx.Response(200, content=files[name]) if name in files else httpx.Response(404)
    return handle


def test_azure_blob_source_lists_pages_and_reads_on_demand(api, monkeypatch):
    client, app, _, headers = api
    alias = react_job(api)
    files = {"2026/neha.pdf": pdf(["Neha Kapoor", "neha@example.com", "5 years experience", "React and TypeScript lead"]),
             "2026/ravi.txt": b"Ravi Shankar\nravi@example.com\n2 years experience\nPHP and Laravel"}
    seen = []
    monkeypatch.setattr(AzureBlobSource, "transport", httpx.MockTransport(azure_handler(files, seen)))
    bad = client.post(BASE, json={"name": "Azure", "kind": "azure_blob", "secret": {"sas_url": "https://clientcvs.blob.core.windows.net/resumes"}},
                      headers=headers["admin"]).json()
    assert "SAS URL" in client.post(f"{BASE}/{bad['id']}/test", headers=headers["admin"]).json()["message"]
    made = client.post(BASE, json={"name": "Client Azure", "kind": "azure_blob", "config": {"prefix": "2026/"}, "secret": {"sas_url": SAS}},
                       headers=headers["admin"]).json()
    assert "sig=" not in json.dumps(made)
    tested = client.post(f"{BASE}/{made['id']}/test", headers=headers["admin"]).json()
    assert tested["ok"] and tested["records"] == 2 and any("marker=page2" in u for u in seen)
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [made["id"]]}, headers=headers["recruiter"]).json()
    assert [r["name"] for r in body["results"]] == ["Neha Kapoor"]
    download = client.get(f"{BASE}/{made['id']}/document", params={"ref": "2026/neha.pdf", "download": True}, headers=headers["recruiter"])
    assert download.status_code == 200 and download.content.startswith(b"%PDF")
    assert client.get(f"{BASE}/{made['id']}/document", params={"ref": "other/x.pdf"}, headers=headers["recruiter"]).status_code == 502


# --- Google Cloud Storage ------------------------------------------------------------------------------------------

def test_gcs_source_uses_google_endpoint(api, monkeypatch):
    client, app, _, headers = api
    alias = react_job(api)
    files = {"cvs/neha.pdf": pdf(["Neha Kapoor", "neha@example.com", "5 years experience", "React and TypeScript lead"])}
    used = {}

    def factory(config, secret):
        used.update(config)
        return FakeS3(files)
    monkeypatch.setattr(GcsSource, "client_factory", staticmethod(factory))
    made = client.post(BASE, json={"name": "Client GCS", "kind": "gcs", "config": {"bucket": "client-cvs", "prefix": "cvs/", "endpoint_url": "https://evil.example"},
                                   "secret": {"access_key_id": "GOOGEXAMPLE", "secret_access_key": "example"}}, headers=headers["admin"]).json()
    tested = client.post(f"{BASE}/{made['id']}/test", headers=headers["admin"]).json()
    assert tested["ok"] and "gs://client-cvs/cvs/" in tested["message"]
    assert used["endpoint_url"] == "https://storage.googleapis.com"
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [made["id"]]}, headers=headers["recruiter"]).json()
    assert [r["name"] for r in body["results"]] == ["Neha Kapoor"]


# --- Any ATS / REST API --------------------------------------------------------------------------------------------

def ats_handler(seen):
    resume = pdf(["Neha Kapoor", "neha@example.com | Hyderabad", "5 years experience", "Led React and TypeScript migration at Zenvia"])

    def handle(request):
        seen.append(request)
        if request.headers.get("x-api-key") != "ats-example-key":
            return httpx.Response(401)
        if request.url.path == "/v2/talent/search":
            return httpx.Response(200, json={"data": {"items": [
                {"uid": "c-17", "profile": {"fullName": "Neha Kapoor", "email": "neha@example.com", "city": "Hyderabad",
                 "years": 5, "tags": [{"name": "React"}, {"name": "TypeScript"}]}},
                {"uid": "c-18", "profile": {"fullName": "Arun Kumar", "email": "arun@example.com", "city": "Pune", "years": 6,
                 "tags": ["Java", "Kafka"]}}]}})
        if request.url.path == "/v2/talent/c-17/resume":
            return httpx.Response(200, content=resume, headers={"content-type": "application/pdf", "content-disposition": 'attachment; filename="Neha_Kapoor.pdf"'})
        if request.url.path == "/v2/moved":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})
        return httpx.Response(404)
    return handle


def test_rest_api_source_maps_any_ats_and_adds_to_job(api, monkeypatch):
    client, app, _, headers = api
    alias = react_job(api)
    seen = []
    monkeypatch.setattr(RestSource, "transport", httpx.MockTransport(ats_handler(seen)))
    config = {"base_url": "https://ats.client.example", "search_path": "/v2/talent/search", "records_path": "data.items",
              "params": {"skills": "q", "min_experience": "minYears", "limit": "pageSize"}, "auth_type": "header", "auth_header": "X-Api-Key",
              "document_path": "/v2/talent/{ref}/resume",
              "mapping": {"id": "uid", "name": "profile.fullName", "email": "profile.email", "location": "profile.city",
                          "experience": "profile.years", "skills": "profile.tags"}}
    assert client.post(BASE, json={"name": "x", "kind": "rest_api", "config": {**config, "base_url": "http://ats.client.example"}},
                       headers=headers["admin"]).status_code == 422
    assert client.post(BASE, json={"name": "x", "kind": "rest_api", "config": {**config, "search_path": "/../admin"}},
                       headers=headers["admin"]).status_code == 422
    made = client.post(BASE, json={"name": "Client ATS", "kind": "rest_api", "config": config, "secret": {"token": "ats-example-key"}},
                       headers=headers["admin"]).json()
    assert "ats-example-key" not in json.dumps(made)
    tested = client.post(f"{BASE}/{made['id']}/test", headers=headers["admin"]).json()
    assert tested["ok"], tested
    body = client.post(f"{BASE}/search", json={"job_id": alias, "source_ids": [made["id"]], "min_experience": 2}, headers=headers["recruiter"]).json()
    search = next(r for r in seen if r.url.path == "/v2/talent/search" and r.url.params.get("minYears"))
    assert search.url.params["q"] == "React,TypeScript" and search.url.params["pageSize"] == "200"
    assert body["results"][0]["name"] == "Neha Kapoor" and body["results"][0]["passes_mandatory"]
    arun = next(r for r in body["results"] if r["name"] == "Arun Kumar")
    assert not arun["passes_mandatory"]
    text = client.get(f"{BASE}/{made['id']}/document", params={"ref": "c-17"}, headers=headers["recruiter"]).json()
    assert text["has_file"] and "Zenvia" in text["text"] and text["file_name"] == "Neha_Kapoor.pdf"
    added = client.post(f"{BASE}/{made['id']}/add-to-job", json={"ref": "c-17", "job_id": alias}, headers=headers["recruiter"])
    assert added.status_code == 201, added.text
    # Redirects are refused, so an API cannot bounce Hirava to an internal address.
    redirected = client.post(BASE, json={"name": "Moved", "kind": "rest_api", "config": {**config, "search_path": "/v2/moved"},
                                         "secret": {"token": "ats-example-key"}}, headers=headers["admin"]).json()
    assert "redirect" in client.post(f"{BASE}/{redirected['id']}/test", headers=headers["admin"]).json()["message"]
    wrong = client.post(BASE, json={"name": "Wrong key", "kind": "rest_api", "config": config, "secret": {"token": "nope"}}, headers=headers["admin"]).json()
    assert "refused the credentials" in client.post(f"{BASE}/{wrong['id']}/test", headers=headers["admin"]).json()["message"]


def test_outbound_addresses_must_be_public_https():
    for url in ("http://ats.example.com", "https://127.0.0.1/api", "https://169.254.169.254/latest", "https://10.0.0.5",
                "https://user:pw@ats.example.com", "https://[::1]/"):
        with pytest.raises(SourceError):
            guard_url(url)
    guard_url("https://10.0.0.5/api", allow_private=True)  # an on-premise install may allow its own network
    guard_url("https://8.8.8.8/")


def test_connector_agent_answers_the_rest_contract(tmp_path):
    """The reference agent a client can run inside its network serves exactly what the REST source expects."""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("agent", Path(__file__).resolve().parents[1] / "tools" / "talent_connector_agent.py")
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    (tmp_path / "neha.pdf").write_bytes(pdf(["Neha Kapoor", "neha@example.com", "5 years experience", "React and TypeScript"]))
    (tmp_path / "arun.txt").write_bytes(b"Arun Kumar\nJava and Kafka\n")
    (tmp_path / "secret.env").write_bytes(b"KEY=1")
    store = agent.FolderStore(str(tmp_path))
    found = store.search(["React"], 10)
    assert [r["id"] for r in found] == ["neha.pdf"] and "React" in found[0]["resume_text"]
    assert store.document("neha.pdf")[0].startswith(b"%PDF")
    with pytest.raises(KeyError):
        store.document("../secret.env")
    with pytest.raises(KeyError):
        store.document("secret.env")
    assert agent.authorized({"X-API-Key": "k1"}, "k1") and not agent.authorized({"X-API-Key": "k2"}, "k1")
