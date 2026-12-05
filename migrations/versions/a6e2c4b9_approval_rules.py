"""Configurable approval rules and the manager step of two-step leave approval."""
from alembic import op
import sqlalchemy as sa

revision = 'a6e2c4b9'
down_revision = 'f3c7d1a8'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('approval_settings', *base(),
        sa.Column('settings', sa.JSON(), nullable=False),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('customer_id'))
    op.create_index('ix_approval_settings_customer_id', 'approval_settings', ['customer_id'])
    op.create_table('leave_manager_approvals', *base(),
        sa.Column('leave_request_id', sa.String(100), nullable=False),
        sa.Column('approved_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('approved_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('note', sa.Text()),
        sa.UniqueConstraint('customer_id', 'leave_request_id'))
    for column in ('customer_id', 'leave_request_id'):
        op.create_index(f'ix_leave_manager_approvals_{column}', 'leave_manager_approvals', [column])


def downgrade():
    op.drop_table('leave_manager_approvals')
    op.drop_table('approval_settings')
