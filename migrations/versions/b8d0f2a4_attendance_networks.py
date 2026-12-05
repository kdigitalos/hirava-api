"""Office-network check-in: allowed networks per work site, company check-in rule, punch IP address."""
from alembic import op
import sqlalchemy as sa

revision = 'b8d0f2a4'
down_revision = 'a7c9e1f3'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('work_sites', sa.Column('networks', sa.JSON(), nullable=False, server_default='[]'))
    op.alter_column('punch_locations', 'latitude', existing_type=sa.Float(), nullable=True)
    op.alter_column('punch_locations', 'longitude', existing_type=sa.Float(), nullable=True)
    op.add_column('punch_locations', sa.Column('ip_address', sa.String(45)))
    op.add_column('punch_locations', sa.Column('network_site_id', sa.String(36), sa.ForeignKey('work_sites.id')))
    op.create_table('attendance_rules',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('mode', sa.String(20), nullable=False),
        sa.Column('exempt_employee_ids', sa.JSON(), nullable=False),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.UniqueConstraint('customer_id'))
    op.create_index('ix_attendance_rules_customer_id', 'attendance_rules', ['customer_id'])


def downgrade():
    op.drop_table('attendance_rules')
    op.drop_column('punch_locations', 'network_site_id')
    op.drop_column('punch_locations', 'ip_address')
    op.drop_column('work_sites', 'networks')
