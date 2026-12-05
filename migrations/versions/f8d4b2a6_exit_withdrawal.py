"""An employee can withdraw their own resignation before HR approves it."""
from alembic import op
import sqlalchemy as sa

revision = 'f8d4b2a6'
down_revision = 'e6c2a9d7'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('exit_workflows', sa.Column('withdrawn_at', sa.DateTime(timezone=True)))
    op.add_column('exit_workflows', sa.Column('withdrawal_reason', sa.Text()))


def downgrade():
    op.drop_column('exit_workflows', 'withdrawal_reason')
    op.drop_column('exit_workflows', 'withdrawn_at')
