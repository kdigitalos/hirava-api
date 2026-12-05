"""Additive assignable roles per account; the primary role column is unchanged."""
from alembic import op
import sqlalchemy as sa

revision = 'a7c3e1d9'
down_revision = 'f966de08'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('extra_roles', sa.JSON(), nullable=False, server_default=sa.text("'[]'")))


def downgrade():
    op.drop_column('users', 'extra_roles')
