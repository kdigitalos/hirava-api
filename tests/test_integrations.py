"""Company-managed integrations: encrypted keys, masked display, immediate effect, tests without sending, audit."""
import httpx

from app.agents.providers import provider_config
from app.modules.integrations import router as integrations
from app.modules.integrations.models import IntegrationSetting

BASE = "/api/v1/integrations"
OPENAI_KEY = "sk-test-company-key-0000000000000000abcd"


def provider(request_log):
    def handle(request):
        request_log.append(request)
        token = request.headers.get("authorization", "")
        if "api.openai.com" in str(request.url) or "api.groq.com" in str(request.url):
            if token != f"Bearer {OPENAI_KEY}":
                return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-realtime-mini"}]})
        if "sendgrid" in str(request.url):
            return httpx.Response(200, json={"scopes": ["mail.send"]})
        return httpx.Response(404)
    return httpx.MockTransport(handle)


def test_company_ai_key_is_encrypted_masked_applied_and_reversible(api, monkeypatch):
    client, app, users, headers = api
    calls = []
    monkeypatch.setattr(integrations, "transport", provider(calls))
    assert client.get(BASE, headers=headers["hr"]).status_code == 403
    listed = client.get(BASE, headers=headers["admin"]).json()["integrations"]
    assert {i["kind"]: i["source"] for i in listed}["ai"] in ("platform", "none")
    assert client.put(BASE + "/ai", json={"provider": "openai"}, headers=headers["admin"]).status_code == 422
    saved = client.put(BASE + "/ai", json={"provider": "openai", "api_key": OPENAI_KEY, "model": "gpt-4o-mini"}, headers=headers["admin"])
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["source"] == "company" and body["key_hint"] == "…abcd" and OPENAI_KEY not in saved.text
    with app.state.sessions() as db:
        stored = db.query(IntegrationSetting).one()
        assert OPENAI_KEY not in (stored.secret or "") and OPENAI_KEY not in str(stored.config)
    # The running settings use the company's key at once, without a restart.
    settings = app.state.settings
    assert settings.openai_api_key.get_secret_value() == OPENAI_KEY and provider_config(settings).ready
    assert app.state.base_settings.openai_api_key.get_secret_value() != OPENAI_KEY
    # Saving again without a key keeps the saved one.
    again = client.put(BASE + "/ai", json={"provider": "openai", "model": "gpt-4o-mini"}, headers=headers["admin"]).json()
    assert again["key_hint"] == "…abcd"
    tested = client.post(BASE + "/ai/test", headers=headers["admin"]).json()
    assert tested["ok"] and tested["status"] == "ok" and "gpt-4o-mini" in tested["message"]
    assert calls and calls[-1].url.path == "/v1/models"  # only lists models: no generation, no cost
    bad_model = client.put(BASE + "/ai", json={"provider": "openai", "model": "gpt-9"}, headers=headers["admin"]).json()
    assert bad_model["status"] == "untested"
    assert "not available" in client.post(BASE + "/ai/test", headers=headers["admin"]).json()["message"]
    wrong = client.put(BASE + "/ai", json={"provider": "openai", "api_key": "sk-wrong-key-123456789"}, headers=headers["admin"]).json()
    assert not client.post(BASE + "/ai/test", headers=headers["admin"]).json()["ok"] and wrong["key_hint"] == "…6789"
    audit = client.get("/api/v1/audit?action=integration.ai.saved", headers=headers["admin"])
    assert audit.status_code == 200 and OPENAI_KEY not in audit.text and "sk-wrong" not in audit.text
    # Removing it returns to the platform settings.
    reset = client.delete(BASE + "/ai", headers=headers["admin"]).json()
    assert reset["source"] in ("platform", "none") and app.state.settings.openai_api_key.get_secret_value() != "sk-wrong-key-123456789"


def test_company_email_settings_switch_delivery(api, monkeypatch):
    client, app, users, headers = api
    monkeypatch.setattr(integrations, "transport", provider([]))
    assert client.put(BASE + "/email", json={"mode": "smtp", "from_address": "hr@kdigital.example", "host": "smtp.kdigital.example"},
                      headers=headers["admin"]).status_code == 422
    saved = client.put(BASE + "/email", json={"mode": "smtp", "from_address": "HR@kdigital.example", "host": "smtp.kdigital.example",
                       "port": 587, "username": "hr@kdigital.example", "password": "example-password"}, headers=headers["admin"])
    assert saved.status_code == 200, saved.text
    assert saved.json()["password_set"] and "example-password" not in saved.text and saved.json()["from_address"] == "hr@kdigital.example"
    settings = app.state.settings
    assert settings.smtp_host == "smtp.kdigital.example" and settings.smtp_password.get_secret_value() == "example-password"
    assert settings.sendgrid_api_key.get_secret_value() == "" and settings.mail_from == "hr@kdigital.example"
    grid = client.put(BASE + "/email", json={"mode": "sendgrid", "from_address": "hr@kdigital.example", "api_key": "SG.example-key-wxyz"},
                      headers=headers["admin"]).json()
    assert grid["key_hint"] == "…wxyz" and app.state.settings.sendgrid_api_key.get_secret_value() == "SG.example-key-wxyz"
    assert client.post(BASE + "/email/test", headers=headers["admin"]).json()["ok"]


def test_settings_refresh_in_other_processes(api):
    client, app, users, headers = api
    with app.state.sessions.begin() as db:
        db.add(IntegrationSetting(customer_id=app.state.settings.customer_id, kind="ai", config={"provider": "groq", "model": "llama-3.3-70b-versatile"},
                                  secret=integrations.seal(app.state.settings, {"api_key": "gsk_written_by_another_process_1234"}), status="untested"))
    # Another process saved it; this one notices on the next request after the refresh interval.
    app.state.integrations_loaded_at = 0
    client.get("/api/v1/auth/me", headers=headers["admin"])
    assert app.state.settings.groq_api_key.get_secret_value() == "gsk_written_by_another_process_1234"
    assert app.state.settings.ai_provider == "groq"
