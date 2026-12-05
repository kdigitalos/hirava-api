"""Private application status links for public applicants."""
from alembic import op
import sqlalchemy as sa

revision = 'f2c6d8a3'
down_revision = 'e8a4b9d2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('application_status_links',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('candidate_id', sa.Integer(), nullable=False),
        sa.Column('link_hash', sa.String(64), nullable=False, unique=True))
    op.create_index('ix_application_status_links_customer_id', 'application_status_links', ['customer_id'])
    op.create_index('ix_application_status_links_candidate_id', 'application_status_links', ['candidate_id'])


def downgrade():
    op.drop_table('application_status_links')
