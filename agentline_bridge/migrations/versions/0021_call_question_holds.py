"""call questions: count the "still working" holds, so a question can be held more than once (v0.29.0)

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa


revision = '0021'
down_revision = '0020'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('call_questions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('holds', sa.Integer(), nullable=False, server_default='0'))
    # a question already holding has had its one hold
    op.execute("UPDATE call_questions SET holds=1 WHERE outcome='holding'")


def downgrade():
    with op.batch_alter_table('call_questions', schema=None) as batch_op:
        batch_op.drop_column('holds')
