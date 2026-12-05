"""Company-managed integrations (AI provider key, email delivery), secrets encrypted."""
from alembic import op
import sqlalchemy as sa

revision = 'a7c9e1f3'
down_revision = 'f6b8d0e2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('integration_settings',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('config', sa.JSON(), nullable=False),
        sa.Column('secret', sa.Text()),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('status_message', sa.String(500)),
        sa.Column('tested_at', sa.DateTime(timezone=True)),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('customer_id', 'kind'))
    op.create_index('ix_integration_settings_customer_id', 'integration_settings', ['customer_id'])


def downgrade():
    op.drop_table('integration_settings')
