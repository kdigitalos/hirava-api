"""Work sites for geo-fenced self-service attendance and recorded punch locations."""
from alembic import op
import sqlalchemy as sa

revision = 'a3f9e1c7'
down_revision = 'f2c6d8a3'
branch_labels = None
depends_on = None


def record_columns():
    return [sa.Column('id', sa.String(36), primary_key=True), sa.Column('customer_id', sa.String(100), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False), sa.Column('version', sa.Integer(), nullable=False)]


def upgrade():
    op.create_table('work_sites', *record_columns(),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('latitude', sa.Float(), nullable=False),
        sa.Column('longitude', sa.Float(), nullable=False),
        sa.Column('radius_m', sa.Integer(), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False))
    op.create_index('ix_work_sites_customer_id', 'work_sites', ['customer_id'])
    op.create_table('punch_locations', *record_columns(),
        sa.Column('attendance_record_id', sa.String(100), nullable=False),
        sa.Column('employee_id', sa.String(100), nullable=False),
        sa.Column('kind', sa.String(3), nullable=False),
        sa.Column('latitude', sa.Float(), nullable=False),
        sa.Column('longitude', sa.Float(), nullable=False),
        sa.Column('accuracy_m', sa.Float()),
        sa.Column('site_id', sa.String(36), sa.ForeignKey('work_sites.id')),
        sa.Column('distance_m', sa.Float()))
    for column in ('customer_id', 'attendance_record_id', 'employee_id'):
        op.create_index(f'ix_punch_locations_{column}', 'punch_locations', [column])


def downgrade():
    op.drop_table('punch_locations')
    op.drop_table('work_sites')
