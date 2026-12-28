"""contact grants: people allowed automatically when the assistant adds, calls or texts them (v0.32.0)

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0022'
down_revision = '0021'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('contact_grants',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('code', sa.String(length=8), nullable=False),
    sa.Column('added', sa.Boolean(), nullable=False, server_default='0'),
    sa.Column('before_json', sa.Text(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('undone_at', sa.BigInteger(), nullable=True),
    sa.Column('undone_by', sa.String(length=64), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('contact_grants', schema=None) as batch_op:
        batch_op.create_index('contact_grants_code', ['code', 'created_at'], unique=False)
        batch_op.create_index('contact_grants_created', ['created_at'], unique=False)


def downgrade():
    with op.batch_alter_table('contact_grants', schema=None) as batch_op:
        batch_op.drop_index('contact_grants_created')
        batch_op.drop_index('contact_grants_code')
    op.drop_table('contact_grants')
