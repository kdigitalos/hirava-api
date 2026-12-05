"""Monthly payroll runs and payslips."""
from alembic import op
import sqlalchemy as sa

revision = 'f6b8d0e2'
down_revision = 'e5a7c9d1'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True), sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False), sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('payroll_runs', *base(),
        sa.Column('period', sa.Date(), nullable=False),
        sa.Column('pay_group_id', sa.String(36)),
        sa.Column('scope_name', sa.String(160), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('totals', sa.JSON(), nullable=False),
        sa.Column('note', sa.String(1000)),
        sa.Column('review_note', sa.String(1000)),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('calculated_at', sa.DateTime(timezone=True)),
        sa.Column('submitted_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('submitted_at', sa.DateTime(timezone=True)),
        sa.Column('approved_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('approved_at', sa.DateTime(timezone=True)),
        sa.Column('self_approved', sa.Boolean(), nullable=False),
        sa.Column('published_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('published_at', sa.DateTime(timezone=True)))
    for column in ('customer_id', 'period', 'status'):
        op.create_index(f'ix_payroll_runs_{column}', 'payroll_runs', [column])
    op.create_table('payslips', *base(),
        sa.Column('run_id', sa.String(36), sa.ForeignKey('payroll_runs.id'), nullable=False),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('employee_code', sa.String(60)),
        sa.Column('employee_name', sa.String(200), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('exclusion_reason', sa.String(500)),
        sa.Column('days_in_period', sa.Numeric(5, 2), nullable=False),
        sa.Column('employed_days', sa.Numeric(5, 2), nullable=False),
        sa.Column('lop_days_auto', sa.Numeric(5, 2), nullable=False),
        sa.Column('lop_days_manual', sa.Numeric(5, 2)),
        sa.Column('paid_days', sa.Numeric(5, 2), nullable=False),
        sa.Column('structure_code', sa.String(40)),
        sa.Column('structure_name', sa.String(160)),
        sa.Column('structure_effective_from', sa.Date()),
        sa.Column('tax_regime', sa.String(3)),
        sa.Column('lines', sa.JSON(), nullable=False),
        sa.Column('adjustments', sa.JSON(), nullable=False),
        sa.Column('full_gross', sa.Numeric(14, 2), nullable=False),
        sa.Column('gross', sa.Numeric(14, 2), nullable=False),
        sa.Column('deductions', sa.Numeric(14, 2), nullable=False),
        sa.Column('reimbursements', sa.Numeric(14, 2), nullable=False),
        sa.Column('employer_contributions', sa.Numeric(14, 2), nullable=False),
        sa.Column('net_pay', sa.Numeric(14, 2), nullable=False),
        sa.Column('warnings', sa.JSON(), nullable=False),
        sa.Column('payment', sa.JSON(), nullable=False),
        sa.Column('note', sa.String(500)),
        sa.UniqueConstraint('run_id', 'employee_id'))
    for column in ('customer_id', 'run_id', 'employee_id'):
        op.create_index(f'ix_payslips_{column}', 'payslips', [column])


def downgrade():
    op.drop_table('payslips')
    op.drop_table('payroll_runs')
