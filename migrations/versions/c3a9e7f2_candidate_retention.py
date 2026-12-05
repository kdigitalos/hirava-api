"""Candidate data retention settings and the erasure register."""
from alembic import op
import sqlalchemy as sa

revision = 'c3a9e7f2'
down_revision = 'b7f3d5c1'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('candidate_retention_settings', *base(),
        sa.Column('retention_days', sa.Integer(), nullable=False),
        sa.Column('statuses', sa.JSON(), nullable=False),
        sa.Column('automatic', sa.Boolean(), nullable=False),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('customer_id'))
    op.create_index('ix_candidate_retention_settings_customer_id', 'candidate_retention_settings', ['customer_id'])
    op.create_table('candidate_erasures', *base(),
        sa.Column('candidate_id', sa.Integer(), nullable=False),
        sa.Column('job_alias', sa.Integer()),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('erased_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('erased_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('resume_deleted', sa.Boolean(), nullable=False))
    for column in ('customer_id', 'candidate_id'):
        op.create_index(f'ix_candidate_erasures_{column}', 'candidate_erasures', [column])


def downgrade():
    op.drop_table('candidate_erasures')
    op.drop_table('candidate_retention_settings')
