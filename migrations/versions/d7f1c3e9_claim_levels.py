"""Multi-level expense claims: reporting manager, finance approval and payment."""
from alembic import op
import sqlalchemy as sa

revision = 'd7f1c3e9'
down_revision = 'c5e8a2b7'
branch_labels = None
depends_on = None

COLUMNS = (('manager_id', sa.String(36), True), ('manager_reviewed_by', sa.String(36), True),
           ('manager_reason', sa.Text(), False), ('paid_by', sa.String(36), True),
           ('paid_at', sa.DateTime(timezone=True), False), ('payment_reference', sa.String(100), False))


def upgrade():
    for name, kind, user_reference in COLUMNS:
        references = [sa.ForeignKey('users.id')] if user_reference else []
        op.add_column('expense_claims', sa.Column(name, kind, *references, nullable=True))


def downgrade():
    for name, _, _ in reversed(COLUMNS):
        op.drop_column('expense_claims', name)
