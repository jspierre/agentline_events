"""outgoing checks

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-12 13:11:41.406135
"""
from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('held_messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('code', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('why', sa.String(length=255), nullable=True))



def downgrade():
    with op.batch_alter_table('held_messages', schema=None) as batch_op:
        batch_op.drop_column('why')
        batch_op.drop_column('code')

