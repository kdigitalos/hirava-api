"""Native offboarding workflow: manager acceptance, exit interview, rehire and access revocation."""
from alembic import op
import sqlalchemy as sa

revision = 'b4d2f6a1'
down_revision = 'a7c3e1d9'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('exit_workflows',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('exit_request_id', sa.String(100), nullable=False),
        sa.Column('manager_status', sa.String(20), nullable=False),
        sa.Column('manager_note', sa.Text()),
        sa.Column('manager_decided_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('manager_decided_at', sa.DateTime(timezone=True)),
        sa.Column('interview', sa.JSON()),
        sa.Column('interview_submitted_at', sa.DateTime(timezone=True)),
        sa.Column('rehire_eligible', sa.Boolean()),
        sa.Column('rehire_note', sa.Text()),
        sa.Column('access_revoked_at', sa.DateTime(timezone=True)),
        sa.Column('revoked_account_id', sa.String(36), sa.ForeignKey('users.id')),
        sa.UniqueConstraint('customer_id', 'exit_request_id'))
    op.create_index('ix_exit_workflows_customer_id', 'exit_workflows', ['customer_id'])
    op.create_index('ix_exit_workflows_exit_request_id', 'exit_workflows', ['exit_request_id'])


def downgrade():
    op.drop_table('exit_workflows')
