"""Attendance correction requests and idempotent leave accrual runs."""
from alembic import op
import sqlalchemy as sa

revision = 'c5e8a2b7'
down_revision = 'b4d2f6a1'
branch_labels = None
depends_on = None


def record_columns():
    return [sa.Column('id', sa.String(36), primary_key=True), sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False), sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('attendance_corrections', *record_columns(),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('requested_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('work_date', sa.Date(), nullable=False),
        sa.Column('check_in', sa.DateTime(timezone=True), nullable=False),
        sa.Column('check_out', sa.DateTime(timezone=True)),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('decided_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('decided_at', sa.DateTime(timezone=True)),
        sa.Column('decision_note', sa.Text()))
    for column in ('customer_id', 'employee_id', 'status'):
        op.create_index(f'ix_attendance_corrections_{column}', 'attendance_corrections', [column])
    op.create_table('leave_accrual_runs', *record_columns(),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('period', sa.String(7), nullable=False),
        sa.Column('run_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('employees', sa.Integer(), nullable=False),
        sa.Column('details', sa.JSON(), nullable=False),
        sa.UniqueConstraint('customer_id', 'kind', 'period'))
    op.create_index('ix_leave_accrual_runs_customer_id', 'leave_accrual_runs', ['customer_id'])


def downgrade():
    op.drop_table('leave_accrual_runs')
    op.drop_table('attendance_corrections')
