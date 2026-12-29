"""CRM step 2: where a client stands, notes, follow-ups, activity, merging (v0.34.0)

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0024'
down_revision = '0023'
branch_labels = None
depends_on = None

NEW = (('stage', 10), ('source', 10), ('source_note', 120), ('website', 200), ('merged_into', 32))


def upgrade():
    with op.batch_alter_table('contacts', schema=None) as b:
        for name, size in NEW:
            b.add_column(sa.Column(name, sa.String(length=size), nullable=True))
    op.create_table('crm_notes',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('pinned', sa.Boolean(), nullable=False, server_default='0'),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('updated_at', sa.BigInteger(), nullable=False),
    sa.Column('deleted_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('crm_notes_contact', 'crm_notes', ['contact_id', 'created_at'])
    op.create_table('crm_followups',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('what', sa.String(length=200), nullable=False),
    sa.Column('due', sa.String(length=10), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('reminded_at', sa.BigInteger(), nullable=True),
    sa.Column('done_at', sa.BigInteger(), nullable=True),
    sa.Column('done_by', sa.String(length=80), nullable=True),
    sa.Column('removed_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('crm_followups_contact', 'crm_followups', ['contact_id'])
    op.create_index('crm_followups_due', 'crm_followups', ['done_at', 'due'])
    op.create_table('crm_activity',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('akey', sa.String(length=191), nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=True),
    sa.Column('number', sa.String(length=20), nullable=True),
    sa.Column('kind', sa.String(length=12), nullable=False),
    sa.Column('at', sa.BigInteger(), nullable=False),
    sa.Column('outcome', sa.String(length=16), nullable=True),
    sa.Column('seconds', sa.BigInteger(), nullable=True),
    sa.Column('ref', sa.String(length=64), nullable=True),
    sa.Column('title', sa.String(length=120), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('akey', name='crm_activity_key')
    )
    op.create_index('crm_activity_contact', 'crm_activity', ['contact_id', 'at'])
    op.create_index('crm_activity_number', 'crm_activity', ['number', 'at'])
    op.create_index('crm_activity_at', 'crm_activity', ['at'])
    op.create_table('crm_not_same',
    sa.Column('a', sa.String(length=32), nullable=False),
    sa.Column('b', sa.String(length=32), nullable=False),
    sa.PrimaryKeyConstraint('a', 'b')
    )


def downgrade():
    for t in ('crm_not_same', 'crm_activity', 'crm_followups', 'crm_notes'):
        op.drop_table(t)
    with op.batch_alter_table('contacts', schema=None) as b:
        for name, _ in NEW:
            b.drop_column(name)
