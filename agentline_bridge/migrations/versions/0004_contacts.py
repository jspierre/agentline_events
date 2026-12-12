"""contacts

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12 11:07:02.218666
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():

    op.create_table('contact_changes',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('at', sa.BigInteger(), nullable=False),
    sa.Column('actor', sa.String(length=80), nullable=False),
    sa.Column('action', sa.String(length=16), nullable=False),
    sa.Column('changes_json', sa.Text().with_variant(mysql.MEDIUMTEXT(), 'mysql'), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('contact_changes', schema=None) as batch_op:
        batch_op.create_index('contact_changes_contact', ['contact_id', 'at'], unique=False)

    op.create_table('contact_points',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('value', sa.String(length=254), nullable=False),
    sa.Column('label', sa.String(length=40), nullable=True),
    sa.Column('position', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('contact_points', schema=None) as batch_op:
        batch_op.create_index('contact_points_contact', ['contact_id'], unique=False)
        batch_op.create_index('contact_points_value', ['kind', 'value'], unique=False)

    op.create_table('contacts',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('nickname', sa.String(length=80), nullable=True),
    sa.Column('organisation', sa.String(length=120), nullable=True),
    sa.Column('relationship', sa.String(length=80), nullable=True),
    sa.Column('preferred_channel', sa.String(length=8), server_default='any', nullable=False),
    sa.Column('tags_json', sa.Text(), nullable=False),
    sa.Column('addresses_json', sa.Text(), nullable=False),
    sa.Column('dates_json', sa.Text(), nullable=False),
    sa.Column('user_notes', sa.Text(), nullable=True),
    sa.Column('agent_notes', sa.Text(), nullable=True),
    sa.Column('instructions', sa.Text(), nullable=True),
    sa.Column('may_text', sa.Boolean(), server_default='1', nullable=False),
    sa.Column('may_call', sa.Boolean(), server_default='1', nullable=False),
    sa.Column('may_share_private', sa.Boolean(), server_default='0', nullable=False),
    sa.Column('trust_level', sa.String(length=8), server_default='normal', nullable=False),
    sa.Column('is_owner', sa.Boolean(), server_default='0', nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('updated_at', sa.BigInteger(), nullable=False),
    sa.Column('updated_by', sa.String(length=80), nullable=False),
    sa.Column('archived_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.create_index('contacts_name', ['name'], unique=False)




def downgrade():

    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.drop_index('contacts_name')

    op.drop_table('contacts')
    with op.batch_alter_table('contact_points', schema=None) as batch_op:
        batch_op.drop_index('contact_points_value')
        batch_op.drop_index('contact_points_contact')

    op.drop_table('contact_points')
    with op.batch_alter_table('contact_changes', schema=None) as batch_op:
        batch_op.drop_index('contact_changes_contact')

    op.drop_table('contact_changes')

