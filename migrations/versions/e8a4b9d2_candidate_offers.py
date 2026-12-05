"""Offers for live RMS pipeline candidates, with a private response link and hire record."""
from alembic import op
import sqlalchemy as sa

revision = 'e8a4b9d2'
down_revision = 'd7f1c3e9'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('candidate_offers',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('candidate_id', sa.Integer(), nullable=False),
        sa.Column('job_alias', sa.Integer(), nullable=False),
        sa.Column('designation', sa.String(200), nullable=False),
        sa.Column('department', sa.String(200)),
        sa.Column('annual_ctc', sa.String(30), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('joining_date', sa.Date(), nullable=False),
        sa.Column('terms', sa.Text()),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('approved_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('sent_at', sa.DateTime(timezone=True)),
        sa.Column('link_hash', sa.String(64), unique=True),
        sa.Column('link_expires_at', sa.DateTime(timezone=True)),
        sa.Column('responded_at', sa.DateTime(timezone=True)),
        sa.Column('response', sa.JSON()),
        sa.Column('employee_id', sa.String(100)),
        sa.Column('hired_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('hired_at', sa.DateTime(timezone=True)))
    for column in ('customer_id', 'candidate_id', 'job_alias', 'status'):
        op.create_index(f'ix_candidate_offers_{column}', 'candidate_offers', [column])


def downgrade():
    op.drop_table('candidate_offers')
