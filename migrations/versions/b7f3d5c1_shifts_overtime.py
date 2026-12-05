"""Shift master, shift assignments (roster) and overtime requests."""
from alembic import op
import sqlalchemy as sa

revision = 'b7f3d5c1'
down_revision = 'a6e2c4b9'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('shifts', *base(),
        sa.Column('code', sa.String(20), nullable=False),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('start_time', sa.Time(), nullable=False),
        sa.Column('end_time', sa.Time(), nullable=False),
        sa.Column('break_minutes', sa.Integer(), nullable=False),
        sa.Column('grace_minutes', sa.Integer(), nullable=False),
        sa.Column('half_day_minutes', sa.Integer(), nullable=False),
        sa.Column('overtime_after_minutes', sa.Integer(), nullable=False),
        sa.Column('weekly_offs', sa.JSON(), nullable=False),
        sa.Column('color', sa.String(9), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.UniqueConstraint('customer_id', 'code'))
    op.create_index('ix_shifts_customer_id', 'shifts', ['customer_id'])
    op.create_table('shift_assignments', *base(),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('shift_id', sa.String(36), sa.ForeignKey('shifts.id'), nullable=False),
        sa.Column('start_date', sa.Date(), nullable=False),
        sa.Column('end_date', sa.Date()),
        sa.Column('assigned_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False))
    for column in ('customer_id', 'employee_id', 'shift_id', 'start_date'):
        op.create_index(f'ix_shift_assignments_{column}', 'shift_assignments', [column])
    op.create_table('overtime_requests', *base(),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('owner_id', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('work_date', sa.Date(), nullable=False),
        sa.Column('minutes', sa.Integer(), nullable=False),
        sa.Column('recorded_minutes', sa.Integer(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('decided_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('decided_at', sa.DateTime(timezone=True)),
        sa.Column('approved_minutes', sa.Integer()),
        sa.Column('decision_note', sa.Text()),
        sa.UniqueConstraint('customer_id', 'employee_id', 'work_date'))
    for column in ('customer_id', 'employee_id', 'work_date', 'status'):
        op.create_index(f'ix_overtime_requests_{column}', 'overtime_requests', [column])


def downgrade():
    op.drop_table('overtime_requests')
    op.drop_table('shift_assignments')
    op.drop_table('shifts')
