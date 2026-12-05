"""Interview self-scheduling links offered to candidates."""
from alembic import op
import sqlalchemy as sa

revision = 'e6c2a9d7'
down_revision = 'd5b1f8e4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('interview_invites',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('candidate_id', sa.Integer(), nullable=False),
        sa.Column('job_alias', sa.Integer(), nullable=False),
        sa.Column('duration_minutes', sa.Integer(), nullable=False),
        sa.Column('interviewer_ids', sa.JSON(), nullable=False),
        sa.Column('slots', sa.JSON(), nullable=False),
        sa.Column('meeting_platform', sa.String(100), nullable=False),
        sa.Column('interview_type', sa.String(100), nullable=False),
        sa.Column('note', sa.Text()),
        sa.Column('link_hash', sa.String(64), nullable=False, unique=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('booked_start', sa.DateTime(timezone=True)),
        sa.Column('booked_at', sa.DateTime(timezone=True)),
        sa.Column('interview_ref', sa.Integer()),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False))
    for column in ('customer_id', 'candidate_id', 'job_alias', 'status'):
        op.create_index(f'ix_interview_invites_{column}', 'interview_invites', [column])


def downgrade():
    op.drop_table('interview_invites')
