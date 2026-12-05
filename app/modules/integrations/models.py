"""Company-managed integrations: the company's own AI provider key and email delivery settings.

Secrets (API keys, SMTP password) are stored encrypted and are never returned by the API. When a company has not set
an integration, Hirava's platform settings from the server environment are used."""
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class IntegrationSetting(Record):
    __tablename__ = "integration_settings"
    __table_args__ = (UniqueConstraint("customer_id", "kind"),)
    kind: Mapped[str] = mapped_column(String(20))  # ai | email
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="untested")  # untested | ok | failed
    status_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
