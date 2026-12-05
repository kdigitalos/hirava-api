"""Integrations: let a company's administrator manage its own AI provider key and email delivery from the app.

How it works (the same model SaaS HR suites use):
  * Hirava's platform keys live in the server environment / secret manager and are used by default ("Included").
  * A company can bring its own key (AI) or its own mail server or SendGrid account (email). It is stored encrypted,
    shown only as a hint (last four characters), can be tested without sending anything, and is audited.
  * Saved values take effect immediately: the running settings are overlaid with the company's values, and every
    process refreshes them within a minute, so nobody edits .env or restarts the server.
"""
import base64
import json
import logging
import time
from hashlib import sha256
from typing import Literal

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request
from pydantic import Field, SecretStr
from sqlalchemy import select

from app.core.compatibility_routing import APIRouter
from app.core.schemas import Input
from app.core.security import require
from app.core.service import audit
from app.data.database import get_db, utcnow
from .models import IntegrationSetting

router = APIRouter(prefix="/api/v1/integrations", tags=["Integrations"])
admin = require("admin")
log = logging.getLogger(__name__)
REFRESH_SECONDS = 60
KINDS = ("ai", "email")
AI_DEFAULT_MODELS = {"openai": "gpt-4o-mini", "groq": "llama-3.3-70b-versatile"}
AI_ENDPOINTS = {"openai": "https://api.openai.com/v1/models", "groq": "https://api.groq.com/openai/v1/models"}
transport = None  # tests replace this with an httpx.MockTransport


# ---- Encryption -------------------------------------------------------------------------------------------------------

def _fernet(settings):
    secret = settings.talent_source_key.get_secret_value() or settings.jwt_secret.get_secret_value()
    if not secret:
        raise HTTPException(503, "Encryption is not configured on this server.")
    return Fernet(base64.urlsafe_b64encode(sha256(b"hirava-integrations:" + secret.encode()).digest()))


def seal(settings, values):
    values = {k: v for k, v in (values or {}).items() if v}
    return _fernet(settings).encrypt(json.dumps(values).encode()).decode() if values else None


def unseal(settings, token):
    if not token:
        return {}
    try:
        return json.loads(_fernet(settings).decrypt(token.encode()))
    except InvalidToken:
        return {}


def hint(value):
    return f"…{value[-4:]}" if value and len(value) >= 8 else ("set" if value else None)


# ---- Applying company values to the running settings -----------------------------------------------------------------

def overrides(row, settings):
    """Settings fields a saved integration replaces."""
    config, secret = row.config or {}, unseal(settings, row.secret)
    if row.kind == "ai":
        provider = config.get("provider")
        if provider not in AI_DEFAULT_MODELS or not secret.get("api_key"):
            return {}
        model = config.get("model") or AI_DEFAULT_MODELS[provider]
        values = {"ai_provider": provider, "ai_screening_provider": provider, f"{provider}_api_key": SecretStr(secret["api_key"]),
                  f"{provider}_model": model, f"{provider}_screening_model": model}
        if provider == "groq" and secret.get("voice_openai_key"):
            # Live voice interviews always use OpenAI Realtime.
            values["openai_api_key"] = SecretStr(secret["voice_openai_key"])
        return values
    if row.kind == "email":
        sender = config.get("from_address") or ""
        if config.get("mode") == "sendgrid" and secret.get("api_key"):
            return {"sendgrid_api_key": SecretStr(secret["api_key"]), "sendgrid_verified_sender": sender, "mail_from": sender}
        if config.get("mode") == "smtp" and config.get("host"):
            # The company's own mail server; Hirava's SendGrid account is no longer used for this company.
            return {"sendgrid_api_key": SecretStr(""), "smtp_host": config["host"], "smtp_port": int(config.get("port") or 587),
                    "smtp_user": config.get("username") or "", "smtp_password": SecretStr(secret.get("password") or ""), "mail_from": sender}
    return {}


def apply(app):
    """Overlay the company's saved integrations on the platform settings the server started with."""
    base = getattr(app.state, "base_settings", None) or app.state.settings
    app.state.base_settings = base
    values = {}
    try:
        with app.state.sessions() as db:
            for row in db.scalars(select(IntegrationSetting).where(IntegrationSetting.customer_id == base.customer_id)):
                values.update(overrides(row, base))
    except Exception as exc:  # the table may not exist yet before the migration runs
        log.warning("Integrations not applied: %s", exc.__class__.__name__)
    app.state.settings = base.model_copy(update=values) if values else base
    app.state.integrations_loaded_at = time.monotonic()


def refresh_if_stale(app):
    """Other processes pick up a change within REFRESH_SECONDS."""
    if time.monotonic() - getattr(app.state, "integrations_loaded_at", 0) > REFRESH_SECONDS:
        apply(app)


# ---- API --------------------------------------------------------------------------------------------------------------

def row_of(db, user, kind, lock=False):
    query = select(IntegrationSetting).where(IntegrationSetting.customer_id == user.customer_id, IntegrationSetting.kind == kind)
    return db.scalar(query.with_for_update() if lock else query)


def view(request, row, kind):
    base = getattr(request.app.state, "base_settings", None) or request.app.state.settings
    platform = platform_view(base, kind)
    if row is None:
        return {"kind": kind, "source": "platform" if platform["ready"] else "none", "platform": platform}
    secret = unseal(base, row.secret)
    config = row.config or {}
    data = {"kind": kind, "source": "company", "platform": platform, "status": row.status, "status_message": row.status_message,
            "tested_at": row.tested_at, "updated_at": row.updated_at, "version": row.version}
    if kind == "ai":
        data.update(provider=config.get("provider"), model=config.get("model") or AI_DEFAULT_MODELS.get(config.get("provider"), ""),
                    key_hint=hint(secret.get("api_key")), voice_key_hint=hint(secret.get("voice_openai_key")))
    else:
        data.update(mode=config.get("mode"), host=config.get("host"), port=config.get("port"), username=config.get("username"),
                    from_address=config.get("from_address"), key_hint=hint(secret.get("api_key")), password_set=bool(secret.get("password")))
    return data


def platform_view(settings, kind):
    if kind == "ai":
        provider = settings.ai_provider or settings.ai_screening_provider
        key = getattr(settings, f"{provider}_api_key").get_secret_value() if provider in AI_DEFAULT_MODELS else ""
        return {"ready": bool(key), "provider": provider, "voice_ready": bool(settings.openai_api_key.get_secret_value())}
    sendgrid = bool(settings.sendgrid_api_key.get_secret_value() and settings.sendgrid_verified_sender)
    smtp = bool(settings.smtp_host and settings.smtp_user and settings.smtp_password.get_secret_value())
    return {"ready": sendgrid or smtp, "mode": "sendgrid" if sendgrid else "smtp" if smtp else None}


@router.get("")
def integrations(request: Request, user=Depends(admin), db=Depends(get_db)):
    return {"integrations": [view(request, row_of(db, user, kind), kind) for kind in KINDS],
            "notice": "Keys are stored encrypted and never shown again. Changes take effect within a minute without a restart."}


class AiInput(Input):
    provider: Literal["openai", "groq"]
    api_key: str | None = Field(default=None, max_length=400)
    model: str | None = Field(default=None, max_length=80, pattern=r"^[A-Za-z0-9._:/-]*$")
    voice_openai_key: str | None = Field(default=None, max_length=400)


class EmailInput(Input):
    mode: Literal["sendgrid", "smtp"]
    from_address: str = Field(min_length=3, max_length=200, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    api_key: str | None = Field(default=None, max_length=400)
    host: str | None = Field(default=None, max_length=200, pattern=r"^[A-Za-z0-9.-]*$")
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = Field(default=None, max_length=200)
    password: str | None = Field(default=None, max_length=400)


def save(request, user, db, kind, config, secret_updates, keep_secret):
    base = getattr(request.app.state, "base_settings", None) or request.app.state.settings
    row = row_of(db, user, kind, lock=True)
    created = row is None
    if created:
        row = IntegrationSetting(customer_id=user.customer_id, kind=kind)
        db.add(row)
    old = unseal(base, row.secret) if keep_secret else {}
    merged = {**old, **{k: v for k, v in secret_updates.items() if v}}
    row.config, row.secret = config, seal(base, merged)
    row.status, row.status_message, row.tested_at = "untested", None, None
    row.updated_by, row.updated_at = user.id, utcnow()
    db.flush()
    # Never record secret values: only which fields changed.
    audit(db, user, f"integration.{kind}.saved", row, request, config=config, secrets_changed=sorted(k for k, v in secret_updates.items() if v))
    return row, merged


@router.put("/ai")
def save_ai(body: AiInput, request: Request, user=Depends(admin), db=Depends(get_db)):
    current = row_of(db, user, "ai")
    same_provider = current is not None and (current.config or {}).get("provider") == body.provider
    row, merged = save(request, user, db, "ai", {"provider": body.provider, "model": (body.model or "").strip() or None},
                       {"api_key": (body.api_key or "").strip(), "voice_openai_key": (body.voice_openai_key or "").strip()}, same_provider)
    if not merged.get("api_key"):
        raise HTTPException(422, f"Enter the {'OpenAI' if body.provider == 'openai' else 'Groq'} API key.")
    db.commit()
    apply(request.app)
    return view(request, row, "ai")


@router.put("/email")
def save_email(body: EmailInput, request: Request, user=Depends(admin), db=Depends(get_db)):
    current = row_of(db, user, "email")
    same_mode = current is not None and (current.config or {}).get("mode") == body.mode
    if body.mode == "smtp" and not (body.host and body.username):
        raise HTTPException(422, "Enter the mail server, port and user name.")
    config = {"mode": body.mode, "from_address": body.from_address.strip().lower()}
    if body.mode == "smtp":
        config.update(host=body.host, port=body.port or 587, username=body.username)
    row, merged = save(request, user, db, "email", config, {"api_key": (body.api_key or "").strip(), "password": body.password or ""}, same_mode)
    if body.mode == "sendgrid" and not merged.get("api_key"):
        raise HTTPException(422, "Enter the SendGrid API key.")
    if body.mode == "smtp" and not merged.get("password"):
        raise HTTPException(422, "Enter the mail server password.")
    db.commit()
    apply(request.app)
    return view(request, row, "email")


@router.delete("/{kind}")
def reset(kind: Literal["ai", "email"], request: Request, user=Depends(admin), db=Depends(get_db)):
    row = row_of(db, user, kind, lock=True)
    if row is None:
        return view(request, None, kind)
    audit(db, user, f"integration.{kind}.removed", row, request)
    db.delete(row)
    db.commit()
    apply(request.app)
    return view(request, None, kind)


def check_ai(provider, key, model):
    """Lists the provider's models with the key: proves the key works without generating anything (no usage cost)."""
    try:
        with httpx.Client(timeout=15, follow_redirects=False, **({"transport": transport} if transport else {})) as client:
            response = client.get(AI_ENDPOINTS[provider], headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        return False, f"Could not reach {provider}: {exc.__class__.__name__}"
    if response.status_code in (401, 403):
        return False, "The provider rejected this key."
    if response.status_code == 429:
        return False, "The provider says this key is out of quota or rate limited."
    if response.status_code >= 400:
        return False, f"The provider answered {response.status_code}."
    models = {m.get("id") for m in (response.json().get("data") or []) if isinstance(m, dict)}
    if model and models and model not in models:
        return False, f"The key works, but the model {model} is not available to it."
    return True, f"Connected to {'OpenAI' if provider == 'openai' else 'Groq'}" + (f"; model {model} is available." if model else ".")


def check_voice(key):
    ok, message = check_ai("openai", key, None)
    return ok, ("Voice interviews: " + message) if not ok else "Voice interviews: OpenAI key works."


def check_email(config, secret):
    if config.get("mode") == "sendgrid":
        try:
            with httpx.Client(timeout=15, **({"transport": transport} if transport else {})) as client:
                response = client.get("https://api.sendgrid.com/v3/scopes", headers={"Authorization": f"Bearer {secret.get('api_key', '')}"})
        except httpx.HTTPError as exc:
            return False, f"Could not reach SendGrid: {exc.__class__.__name__}"
        if response.status_code >= 400:
            return False, "SendGrid rejected this key." if response.status_code in (401, 403) else f"SendGrid answered {response.status_code}."
        scopes = response.json().get("scopes") or []
        return ("mail.send" in scopes, "Connected to SendGrid." if "mail.send" in scopes else "The key works but cannot send mail (mail.send permission missing).")
    import smtplib
    import ssl
    port = int(config.get("port") or 587)
    try:
        factory = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with factory(config["host"], port, timeout=15, **({"context": ssl.create_default_context()} if port == 465 else {})) as smtp:
            if port != 465:
                smtp.starttls(context=ssl.create_default_context())
            smtp.login(config.get("username") or "", secret.get("password") or "")
    except smtplib.SMTPAuthenticationError:
        return False, "The mail server rejected the user name or password."
    except Exception as exc:
        return False, f"Could not sign in to the mail server: {exc.__class__.__name__}"
    return True, "Signed in to the mail server (no email was sent)."


@router.post("/{kind}/test")
def test(kind: Literal["ai", "email"], request: Request, user=Depends(admin), db=Depends(get_db)):
    row = row_of(db, user, kind, lock=True)
    if row is None:
        raise HTTPException(404, "Save the settings first.")
    base = getattr(request.app.state, "base_settings", None) or request.app.state.settings
    secret, config = unseal(base, row.secret), row.config or {}
    if kind == "ai":
        ok, message = check_ai(config["provider"], secret.get("api_key", ""), config.get("model") or AI_DEFAULT_MODELS[config["provider"]])
        if ok and secret.get("voice_openai_key"):
            ok, extra = check_voice(secret["voice_openai_key"])
            message = f"{message} {extra}"
    else:
        ok, message = check_email(config, secret)
    row.status, row.status_message, row.tested_at = ("ok" if ok else "failed"), message[:500], utcnow()
    db.flush()
    audit(db, user, f"integration.{kind}.tested", row, request, ok=ok)
    return {**view(request, row, kind), "ok": ok, "message": message}
