"""send pauses

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-12 14:46:28.346321
"""
from alembic import op
import sqlalchemy as sa


revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('send_pauses',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=True),
    sa.Column('reason', sa.String(length=32), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('until_at', sa.BigInteger(), nullable=False),
    sa.Column('lifted_at', sa.BigInteger(), nullable=True),
    sa.Column('lifted_by', sa.String(length=64), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('send_pauses', schema=None) as batch_op:
        batch_op.create_index('send_pauses_number', ['number', 'until_at'], unique=False)



def downgrade():
    with op.batch_alter_table('send_pauses', schema=None) as batch_op:
        batch_op.drop_index('send_pauses_number')

    op.drop_table('send_pauses')
