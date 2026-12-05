"""Exit notice-period override and handover checklist."""
from alembic import op
import sqlalchemy as sa

revision = 'b8d4c2e6'
down_revision = 'a3f9e1c7'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('exit_workflows', sa.Column('notice_days', sa.Integer(), nullable=True))
    op.add_column('exit_workflows', sa.Column('handover', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('exit_workflows', 'handover')
    op.drop_column('exit_workflows', 'notice_days')
