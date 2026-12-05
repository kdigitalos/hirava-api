"""Promotions, transfers and salary revisions with approval and effective dates."""
from alembic import op
import sqlalchemy as sa

revision = 'f3c7d1a8'
down_revision = 'e1b5c9d3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('job_changes',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('change_type', sa.String(30), nullable=False),
        sa.Column('effective_date', sa.Date(), nullable=False),
        sa.Column('changes', sa.JSON(), nullable=False),
        sa.Column('previous', sa.JSON(), nullable=False),
        sa.Column('salary', sa.JSON()),
        sa.Column('previous_salary', sa.JSON()),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('requested_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('decided_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('decided_at', sa.DateTime(timezone=True)),
        sa.Column('decision_note', sa.Text()),
        sa.Column('self_approved', sa.Boolean(), nullable=False),
        sa.Column('applied_at', sa.DateTime(timezone=True)))
    for column in ('customer_id', 'employee_id', 'effective_date', 'status'):
        op.create_index(f'ix_job_changes_{column}', 'job_changes', [column])


def downgrade():
    op.drop_table('job_changes')
