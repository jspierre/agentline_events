"""admin users: account email with a verified change flow (v0.25.0)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa


revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('admin_users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('email', sa.String(length=254), nullable=True))
        batch_op.add_column(sa.Column('email_verified_at', sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column('email_pending', sa.String(length=254), nullable=True))
        batch_op.add_column(sa.Column('email_token_hash', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('email_token_expires', sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column('email_token_sent_at', sa.BigInteger(), nullable=True))


def downgrade():
    with op.batch_alter_table('admin_users', schema=None) as batch_op:
        for c in ('email_token_sent_at', 'email_token_expires', 'email_token_hash', 'email_pending',
                  'email_verified_at', 'email'):
            batch_op.drop_column(c)
