from datetime import date, datetime
from sqlalchemy import Date, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.data.database import Record


class ExpenseClaim(Record):
    __tablename__ = "expense_claims"
    requester_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    category: Mapped[str] = mapped_column(String(100))
    expense_type: Mapped[str] = mapped_column(String(150))
    expense_date: Mapped[date] = mapped_column(Date)
    amount: Mapped[str] = mapped_column(String(30))
    currency: Mapped[str] = mapped_column(String(3))
    description: Mapped[str] = mapped_column(Text)
    receipt_id: Mapped[str | None] = mapped_column(ForeignKey("documents.id"))
    status: Mapped[str] = mapped_column(String(20), default="draft")
    reviewed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    # Multi-level approval: reporting manager first, then finance/HR, then payment.
    manager_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    manager_reviewed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    manager_reason: Mapped[str | None] = mapped_column(Text)
    paid_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_reference: Mapped[str | None] = mapped_column(String(100))
