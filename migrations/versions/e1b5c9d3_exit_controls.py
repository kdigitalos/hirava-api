"""Exit controls: who filed and approved an exit, and clearance department owners."""
from alembic import op
import sqlalchemy as sa

revision = 'e1b5c9d3'
down_revision = 'd4a8b2f6'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('exit_workflows', sa.Column('initiated_by', sa.String(36), sa.ForeignKey('users.id')))
    op.add_column('exit_workflows', sa.Column('initiated_by_hr', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('exit_workflows', sa.Column('hr_decided_by', sa.String(36), sa.ForeignKey('users.id')))
    op.add_column('exit_workflows', sa.Column('hr_decided_at', sa.DateTime(timezone=True)))
    op.add_column('exit_workflows', sa.Column('self_approved', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table('exit_clearance_owners',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('department', sa.String(20), nullable=False),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.UniqueConstraint('customer_id', 'department', 'user_id'))
    for column in ('customer_id', 'department', 'user_id'):
        op.create_index(f'ix_exit_clearance_owners_{column}', 'exit_clearance_owners', [column])


def downgrade():
    op.drop_table('exit_clearance_owners')
    for column in ('self_approved', 'hr_decided_at', 'hr_decided_by', 'initiated_by_hr', 'initiated_by'):
        op.drop_column('exit_workflows', column)
