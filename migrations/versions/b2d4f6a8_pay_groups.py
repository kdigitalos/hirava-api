"""Pay groups and effective-dated employee pay group memberships."""
from alembic import op
import sqlalchemy as sa

revision = 'b2d4f6a8'
down_revision = 'a1c3e5f7'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('pay_groups', *base(),
        sa.Column('code', sa.String(40), nullable=False),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('description', sa.String(1000)),
        sa.Column('structure_code', sa.String(40), nullable=False),
        sa.Column('frequency', sa.String(20), nullable=False),
        sa.Column('pay_day', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.UniqueConstraint('customer_id', 'code'))
    for column in ('customer_id', 'structure_code'):
        op.create_index(f'ix_pay_groups_{column}', 'pay_groups', [column])
    op.create_table('pay_group_assignments', *base(),
        sa.Column('pay_group_id', sa.String(36), sa.ForeignKey('pay_groups.id'), nullable=False),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('start_date', sa.Date(), nullable=False),
        sa.Column('end_date', sa.Date()),
        sa.Column('start_reason', sa.String(1000), nullable=False),
        sa.Column('end_reason', sa.String(1000)),
        sa.Column('start_kind', sa.String(20), nullable=False),
        sa.Column('end_kind', sa.String(20)),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('ended_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('ended_at', sa.DateTime(timezone=True)))
    for column in ('customer_id', 'pay_group_id', 'employee_id'):
        op.create_index(f'ix_pay_group_assignments_{column}', 'pay_group_assignments', [column])


def downgrade():
    op.drop_table('pay_group_assignments')
    op.drop_table('pay_groups')
