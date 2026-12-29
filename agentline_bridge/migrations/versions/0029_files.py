"""CRM: photos and files (v0.39.0)

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0029'
down_revision = '0028'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('crm_files',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('job_id', sa.Integer(), nullable=True),
    sa.Column('disk_name', sa.String(length=48), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('mime', sa.String(length=40), nullable=True),
    sa.Column('size', sa.BigInteger(), nullable=False),
    sa.Column('thumb', sa.Boolean(), nullable=False),
    sa.Column('caption', sa.String(length=200), nullable=True),
    sa.Column('once', sa.String(length=32), nullable=True),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('removed_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('disk_name', name='crm_files_disk_name'),
    sa.UniqueConstraint('once', name='crm_files_once')
    )
    op.create_index('crm_files_contact', 'crm_files', ['contact_id', 'created_at'])
    op.create_index('crm_files_job', 'crm_files', ['job_id'])
    op.create_index('crm_files_removed', 'crm_files', ['removed_at'])


def downgrade():
    op.drop_table('crm_files')
