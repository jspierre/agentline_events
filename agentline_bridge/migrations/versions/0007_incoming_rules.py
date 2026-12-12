"""incoming rules

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-12 12:52:15.783733
"""
from alembic import op
import sqlalchemy as sa


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('held_messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('reason', sa.String(length=16), nullable=True))

    with op.batch_alter_table('webhook_receipts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('sender', sa.String(length=20), nullable=True))
        batch_op.create_index('webhook_receipts_sender', ['sender', 'received_at'], unique=False)



def downgrade():
    with op.batch_alter_table('webhook_receipts', schema=None) as batch_op:
        batch_op.drop_index('webhook_receipts_sender')
        batch_op.drop_column('sender')

    with op.batch_alter_table('held_messages', schema=None) as batch_op:
        batch_op.drop_column('reason')

