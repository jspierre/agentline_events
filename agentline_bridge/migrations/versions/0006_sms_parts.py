"""sms parts

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-12 12:17:42.963635
"""
from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():

    with op.batch_alter_table('sms_outbox', schema=None) as batch_op:
        batch_op.add_column(sa.Column('group_key', sa.String(length=191), nullable=True))
        batch_op.add_column(sa.Column('part', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('parts', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('segments', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('cost', sa.String(length=12), nullable=True))
        batch_op.create_index('sms_outbox_group', ['group_key', 'part'], unique=False)




def downgrade():

    with op.batch_alter_table('sms_outbox', schema=None) as batch_op:
        batch_op.drop_index('sms_outbox_group')
        batch_op.drop_column('cost')
        batch_op.drop_column('segments')
        batch_op.drop_column('parts')
        batch_op.drop_column('part')
        batch_op.drop_column('group_key')


