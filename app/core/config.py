from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    # Explicit internal account IDs; company admin role alone never grants access.
    platform_admin_user_ids: str = ""
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    environment: Literal["local", "test", "production"] = "local"
    # PostgreSQL only; there is deliberately no local file fallback.
    database_url: str = ""
    customer_id: str = Field(default="local-customer", min_length=1, max_length=100, pattern="^[A-Za-z0-9][A-Za-z0-9_-]*$")
    auth_mode: Literal["local", "auth0"] = "local"
    jwt_secret: SecretStr = SecretStr("")
    token_minutes: int = Field(default=30, ge=1, le=120)
    auth0_domain: str = ""
    auth0_audience: str = ""
    auth0_mgmt_client_id: str = ""
    auth0_mgmt_client_secret: SecretStr = SecretStr("")
    auth0_web_client_id: str = ""
    auth0_connection: str = "Username-Password-Authentication"
    rms_enabled: bool = True
    ai_screening_enabled: bool = False
    ai_recruiter_tools_enabled: bool = False
    ai_screening_on_intake: bool = False
    ai_screening_intake_actor_id: str = ""
    ai_screening_provider: Literal["openai", "groq"] = "openai"
    ai_provider: Literal["openai", "groq"] | None = None
    openai_model: str | None = None
    groq_model: str | None = None
    groq_api_key: SecretStr = SecretStr("")
    groq_screening_model: str = ""
    openai_api_key: SecretStr = SecretStr("")
    openai_screening_model: str = ""
    ai_timeout_seconds: int = Field(default=60, ge=5, le=180)
    hrms_enabled: bool = True
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    recruitment_operations_enabled: bool = False
    ai_voice_interviews_enabled: bool = False
    voice_realtime_model: str = "gpt-realtime-mini"
    voice_realtime_max_minutes: int = Field(default=5, ge=1, le=15)
    voice_transcription_model: str = "gpt-4o-mini-transcribe"
    voice_speech_model: str = "gpt-4o-mini-tts"
    voice_name: str = "coral"
    imported_storage_cleanup_enabled: bool = True
    # Zero-copy talent sources: key that encrypts client connection secrets (falls back to a key derived from
    # JWT_SECRET; set it explicitly so rotating the JWT secret does not lock existing sources), and the server
    # folders a "folder" source may read (comma separated; empty disables folder sources).
    talent_source_key: SecretStr = SecretStr("")
    talent_source_folder_roots: str = ""
    # Allow API and Azure sources on private networks (only for an on-premise install inside the client network).
    talent_source_allow_private: bool = False
    # Shared with the web app's API proxy. Only a request carrying it may state the visitor's IP address
    # (X-Hirava-Client-IP), which office-network check-in relies on. Empty: the connecting address is used.
    proxy_secret: SecretStr = SecretStr("")
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=50 * 1024 * 1024)
    expose_docs: bool = True
    legacy_api_url: str = ""
    aws_region: str = ""
    aws_bucket_name: str = ""
    aws_access_key_id: SecretStr = SecretStr("")
    aws_secret_access_key: SecretStr = SecretStr("")
    aws_session_token: SecretStr = SecretStr("")
    sendgrid_api_key: SecretStr = SecretStr("")
    sendgrid_verified_sender: str = ""
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    mail_from: str = ""
    team_notification_email: str = ""

    @model_validator(mode="after")
    def validate_profile(self):
        if self.legacy_api_url:
            raise ValueError("The Node backend has been removed. Leave LEGACY_API_URL empty.")
        if not self.database_url.startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL (postgresql+psycopg://...)")
        if self.auth_mode == "local" and len(self.jwt_secret.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET must contain at least 32 characters; run scripts/setup_local.py")
        if self.auth_mode == "auth0" and (
            not self.auth0_domain or not self.auth0_audience
            or "/" in self.auth0_domain or ":" in self.auth0_domain
        ):
            raise ValueError("Auth0 requires a bare AUTH0_DOMAIN hostname and AUTH0_AUDIENCE")
        if self.environment == "production":
            if self.auth_mode != "auth0":
                raise ValueError("Production requires Auth0")
            if self.expose_docs or any(not origin.startswith("https://") for origin in self.cors_origins):
                raise ValueError("Production requires HTTPS CORS origins and EXPOSE_DOCS=false")
        return self
