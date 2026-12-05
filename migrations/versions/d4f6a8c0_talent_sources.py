"""Zero-copy talent sources: client repository connections (secrets encrypted) and their access log."""
from alembic import op
import sqlalchemy as sa

revision = 'd4f6a8c0'
down_revision = 'c3e5a7b9'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('talent_sources',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('config', sa.JSON(), nullable=False),
        sa.Column('secret', sa.Text()),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('status_message', sa.String(500)),
        sa.Column('checked_at', sa.DateTime(timezone=True)),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('updated_at', sa.DateTime(timezone=True)))
    op.create_index('ix_talent_sources_customer_id', 'talent_sources', ['customer_id'])
    op.create_table('talent_source_events',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('source_id', sa.String(36)),
        sa.Column('source_name', sa.String(120), nullable=False),
        sa.Column('actor_id', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('actor_name', sa.String(200), nullable=False),
        sa.Column('action', sa.String(30), nullable=False),
        sa.Column('job_id', sa.Integer()),
        sa.Column('purpose', sa.String(300), nullable=False),
        sa.Column('record_refs', sa.JSON(), nullable=False),
        sa.Column('result_count', sa.Integer(), nullable=False),
        sa.Column('details', sa.JSON(), nullable=False))
    for column in ('customer_id', 'source_id'):
        op.create_index(f'ix_talent_source_events_{column}', 'talent_source_events', [column])


def downgrade():
    op.drop_table('talent_source_events')
    op.drop_table('talent_sources')
