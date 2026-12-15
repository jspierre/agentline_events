"""outgoing calls: the name Dante gives for a bare number

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa


revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('outgoing_calls', schema=None) as batch_op:
        batch_op.add_column(sa.Column('contact_name', sa.String(length=120), nullable=True))


def downgrade():
    with op.batch_alter_table('outgoing_calls', schema=None) as batch_op:
        batch_op.drop_column('contact_name')
