"""Optional derived index for file talent sources: experience, location and keyed term hashes only."""
from alembic import op
import sqlalchemy as sa

revision = 'e5a7c9d1'
down_revision = 'd4f6a8c0'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('talent_source_index',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('source_id', sa.String(36), nullable=False),
        sa.Column('ref', sa.String(1000), nullable=False),
        sa.Column('fingerprint', sa.String(200), nullable=False),
        sa.Column('experience_years', sa.Float()),
        sa.Column('location', sa.String(200)),
        sa.Column('term_hashes', sa.JSON(), nullable=False),
        sa.Column('indexed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False))
    for column in ('customer_id', 'source_id', 'expires_at'):
        op.create_index(f'ix_talent_source_index_{column}', 'talent_source_index', [column])


def downgrade():
    op.drop_table('talent_source_index')
