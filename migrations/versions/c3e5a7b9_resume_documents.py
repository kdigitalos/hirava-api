"""Résumé repository: one searchable record per résumé (library uploads and indexed applications)."""
from alembic import op
import sqlalchemy as sa

revision = 'c3e5a7b9'
down_revision = 'b2d4f6a8'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('resume_documents',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(20), nullable=False),
        sa.Column('candidate_id', sa.Integer()),
        sa.Column('receipt', sa.String(32), nullable=False),
        sa.Column('file_name', sa.String(255), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('sha256', sa.String(64)),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('email', sa.String(320)),
        sa.Column('phone', sa.String(40)),
        sa.Column('location', sa.String(200)),
        sa.Column('experience_years', sa.Float()),
        sa.Column('skills', sa.JSON(), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('text_status', sa.String(20), nullable=False),
        sa.Column('added_to', sa.JSON(), nullable=False),
        sa.Column('uploaded_by', sa.String(36), sa.ForeignKey('users.id')),
        sa.Column('updated_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('customer_id', 'receipt', name='uq_resume_documents_receipt'))
    for column in ('customer_id', 'candidate_id', 'sha256', 'email'):
        op.create_index(f'ix_resume_documents_{column}', 'resume_documents', [column])


def downgrade():
    op.drop_table('resume_documents')
