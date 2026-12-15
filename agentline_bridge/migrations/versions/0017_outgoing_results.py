"""outgoing calls: result detail and the return-call note's lifetime

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa


revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('outgoing_calls', schema=None) as batch_op:
        batch_op.add_column(sa.Column('result_detail', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('fact_until', sa.BigInteger(), nullable=True))
        batch_op.create_index('outgoing_calls_fact', ['fact_until'], unique=False)


def downgrade():
    with op.batch_alter_table('outgoing_calls', schema=None) as batch_op:
        batch_op.drop_index('outgoing_calls_fact')
        batch_op.drop_column('fact_until')
        batch_op.drop_column('result_detail')
