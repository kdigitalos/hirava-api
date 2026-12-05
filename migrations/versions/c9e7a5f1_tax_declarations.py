"""Employee tax declarations with Finance verification."""
from alembic import op
import sqlalchemy as sa

revision = 'c9e7a5f1'
down_revision = 'b8d4c2e6'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('tax_declarations',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('owner_id', sa.String(36), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('financial_year', sa.String(7), nullable=False),
        sa.Column('regime', sa.String(3), nullable=False),
        sa.Column('items', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('submitted_at', sa.DateTime(timezone=True)),
        sa.Column('reviewed_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('reviewed_at', sa.DateTime(timezone=True)),
        sa.Column('review_note', sa.Text()),
        sa.UniqueConstraint('customer_id', 'employee_id', 'financial_year'))
    for column in ('customer_id', 'employee_id', 'status'):
        op.create_index(f'ix_tax_declarations_{column}', 'tax_declarations', [column])


def downgrade():
    op.drop_table('tax_declarations')
