"""360 degree review cycles, participants and feedback requests."""
from alembic import op
import sqlalchemy as sa

revision = 'd5b1f8e4'
down_revision = 'c3a9e7f2'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('review_cycles', *base(),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('period_start', sa.Date(), nullable=False),
        sa.Column('period_end', sa.Date(), nullable=False),
        sa.Column('feedback_due', sa.Date(), nullable=False),
        sa.Column('manager_due', sa.Date(), nullable=False),
        sa.Column('questions', sa.JSON(), nullable=False),
        sa.Column('min_peers', sa.Integer(), nullable=False),
        sa.Column('max_peers', sa.Integer(), nullable=False),
        sa.Column('include_direct_reports', sa.Boolean(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('released_at', sa.DateTime(timezone=True)),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False))
    for column in ('customer_id', 'status'):
        op.create_index(f'ix_review_cycles_{column}', 'review_cycles', [column])
    op.create_table('review_participants', *base(),
        sa.Column('cycle_id', sa.String(36), sa.ForeignKey('review_cycles.id'), nullable=False),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('manager_employee_id', sa.String(100)),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('final_rating', sa.Numeric(3, 2)),
        sa.Column('manager_summary', sa.Text()),
        sa.Column('finalized_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('finalized_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('cycle_id', 'employee_id'))
    for column in ('customer_id', 'cycle_id', 'employee_id', 'manager_employee_id'):
        op.create_index(f'ix_review_participants_{column}', 'review_participants', [column])
    op.create_table('review_requests', *base(),
        sa.Column('cycle_id', sa.String(36), sa.ForeignKey('review_cycles.id'), nullable=False),
        sa.Column('participant_id', sa.String(36), sa.ForeignKey('review_participants.id'), nullable=False),
        sa.Column('reviewer_employee_id', sa.String(100), nullable=False),
        sa.Column('relation', sa.String(20), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('answers', sa.JSON(), nullable=False),
        sa.Column('submitted_at', sa.DateTime(timezone=True)),
        sa.Column('decline_reason', sa.Text()),
        sa.Column('nominated_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.UniqueConstraint('participant_id', 'reviewer_employee_id', 'relation'))
    for column in ('customer_id', 'cycle_id', 'participant_id', 'reviewer_employee_id', 'status'):
        op.create_index(f'ix_review_requests_{column}', 'review_requests', [column])


def downgrade():
    op.drop_table('review_requests')
    op.drop_table('review_participants')
    op.drop_table('review_cycles')
