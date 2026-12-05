"""Payroll statutory rule master and employee payroll profiles."""
from alembic import op
import sqlalchemy as sa

revision = 'd4a8b2f6'
down_revision = 'c9e7a5f1'
branch_labels = None
depends_on = None


def base():
    return [sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('payroll_statutory_rules', *base(),
        sa.Column('rule_key', sa.String(80), nullable=False),
        sa.Column('rule_type', sa.String(30), nullable=False),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('state', sa.String(60)),
        sa.Column('employee_category', sa.String(60)),
        sa.Column('params', sa.JSON(), nullable=False),
        sa.Column('effective_from', sa.Date(), nullable=False),
        sa.Column('effective_to', sa.Date()),
        sa.Column('rule_version', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('source_reference', sa.String(500), nullable=False),
        sa.Column('change_reason', sa.String(1000), nullable=False),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('approved_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('approved_at', sa.DateTime(timezone=True)),
        sa.Column('self_approved', sa.Boolean(), nullable=False),
        sa.Column('modified_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('customer_id', 'rule_key', 'rule_version'))
    for column in ('customer_id', 'rule_key', 'rule_type', 'status'):
        op.create_index(f'ix_payroll_statutory_rules_{column}', 'payroll_statutory_rules', [column])
    op.create_table('employee_payroll_profiles', *base(),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('employment_type', sa.String(30), nullable=False),
        sa.Column('state', sa.String(60)),
        sa.Column('work_location', sa.String(160)),
        sa.Column('project', sa.String(160)),
        sa.Column('client', sa.String(160)),
        sa.Column('payroll_group', sa.String(60)),
        sa.Column('confirmation_date', sa.Date()),
        sa.Column('structure_code', sa.String(40)),
        sa.Column('pay_basis', sa.String(10), nullable=False),
        sa.Column('pay_amount', sa.Numeric(14, 2)),
        *[sa.Column(name, sa.Boolean(), nullable=False) for name in (
            'pf_applicable', 'eps_applicable', 'international_worker', 'esi_applicable', 'pt_applicable',
            'lwf_applicable', 'gratuity_applicable', 'tds_applicable')],
        sa.Column('pf_wage_mode', sa.String(10), nullable=False),
        sa.Column('pt_state', sa.String(60)),
        sa.Column('gender', sa.String(10)),
        sa.Column('date_of_birth', sa.Date()),
        sa.Column('pan', sa.String(10)),
        sa.Column('aadhaar_status', sa.String(20)),
        sa.Column('uan', sa.String(12)),
        sa.Column('esic_number', sa.String(17)),
        sa.Column('bank_name', sa.String(120)),
        sa.Column('bank_account', sa.String(18)),
        sa.Column('ifsc', sa.String(11)),
        sa.Column('account_holder', sa.String(160)),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('customer_id', 'employee_id'))
    for column in ('customer_id', 'employee_id'):
        op.create_index(f'ix_employee_payroll_profiles_{column}', 'employee_payroll_profiles', [column])


def downgrade():
    op.drop_table('employee_payroll_profiles')
    op.drop_table('payroll_statutory_rules')
