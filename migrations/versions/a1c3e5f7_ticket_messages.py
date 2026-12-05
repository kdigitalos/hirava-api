"""Replies and internal notes on helpdesk tickets."""
from alembic import op
import sqlalchemy as sa

revision = 'a1c3e5f7'
down_revision = 'f8d4b2a6'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ticket_messages',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('ticket_id', sa.String(100), nullable=False),
        sa.Column('author_id', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('author_name', sa.String(200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('internal', sa.Boolean(), nullable=False))
    for column in ('customer_id', 'ticket_id'):
        op.create_index(f'ix_ticket_messages_{column}', 'ticket_messages', [column])


def downgrade():
    op.drop_table('ticket_messages')
