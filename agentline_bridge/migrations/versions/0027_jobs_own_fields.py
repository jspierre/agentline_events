"""CRM: jobs, and up to five fields the owner names (v0.37.0)

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0027'
down_revision = '0026'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('crm_jobs',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('cents', sa.BigInteger(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('due', sa.String(length=10), nullable=True),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('once', sa.String(length=32), nullable=True),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('updated_at', sa.BigInteger(), nullable=False),
    sa.Column('removed_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('once', name='crm_jobs_once')
    )
    op.create_index('crm_jobs_contact', 'crm_jobs', ['contact_id', 'status'])
    op.create_index('crm_jobs_status', 'crm_jobs', ['status', 'due'])
    op.create_table('crm_job_changes',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('job_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.BigInteger(), nullable=False),
    sa.Column('by_whom', sa.String(length=80), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('crm_job_changes_job', 'crm_job_changes', ['job_id', 'at'])
    op.create_table('crm_fields',
    sa.Column('slot', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('name', sa.String(length=40), nullable=False),
    sa.PrimaryKeyConstraint('slot')
    )
    op.add_column('contacts', sa.Column('own_json', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('contacts', 'own_json')
    op.drop_table('crm_fields')
    op.drop_table('crm_job_changes')
    op.drop_table('crm_jobs')
