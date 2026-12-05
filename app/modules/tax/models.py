from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.data.database import Record


class TaxDeclaration(Record):
    """An employee's income-tax regime choice and investment declarations for one financial year."""
    __tablename__ = "tax_declarations"
    __table_args__ = (UniqueConstraint("customer_id", "employee_id", "financial_year"),)
    employee_id: Mapped[str] = mapped_column(String(100), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    financial_year: Mapped[str] = mapped_column(String(7))
    regime: Mapped[str] = mapped_column(String(3))
    # [{"id", "section", "description", "declared", "approved", "proof_document_id"}]
    items: Mapped[list] = mapped_column(JSON, default=list)
    # draft -> submitted -> verified; returned sends it back to the employee with a note.
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_note: Mapped[str | None] = mapped_column(Text)
